import { useCallback, useEffect, useMemo, useRef, useState, type FormEvent } from "react";
import type { TooltipComponentOption } from "echarts/components";
import * as echarts from "../terminalCharts";
import {
  ApiError,
  apiJson,
  formatNumber,
  formatPct,
  type BacktestSignalCondition,
  type BacktestNewsItem,
  type BacktestTrade,
  type CompareResult,
  type StrategySpec,
} from "../api";
import { chartTheme } from "../chartTheme";
import NewsRow from "./NewsRow";

const SERIES_COLORS = chartTheme.series;
const SENTIMENT_MOMENTUM_ID = "cn_daily_momentum_sentiment";
const PRICE_MOMENTUM_ID = "cn_daily_price_momentum";
const NEWS_ANALYSIS_NOTES = {
  analyzed: "本次模型分析",
  cached: "复用模型结果",
  pending: "",
  outside_window: "超出本次情绪分析时段",
};

type BacktestCurve = echarts.SeriesOption & {
  id: string;
  name: string;
  yAxisIndex: 0 | 1;
  itemStyle: { color: string };
  data: (number | null)[];
};

type BacktestChartStrategy = {
  id: string;
  label: string;
  color: string;
  curves: BacktestCurve[];
  tradesByDate: Map<string, BacktestTrade[]>;
};

const TRADE_REASONS = new Map([
  ["buy_rule", "触发买入规则"],
  ["sell_rule", "触发卖出规则"],
  ["stop_loss", "触发止损"],
  ["take_profit", "触发止盈"],
  ["no_bar_on_trade_date", "缺少当日行情"],
  ["price_limit_exceeded", "触及涨跌停限制"],
  ["outside_bar_range", "模拟成交价超出当日价格区间"],
  ["t_plus_one_or_no_position", "T+1 限制或无可卖持仓"],
  ["volume_participation_limit", "超过成交量限制"],
  ["insufficient_cash_or_limit", "资金或仓位额度不足"],
]);

const SIGNAL_FIELDS = new Map([
  ["close", "收盘价"], ["sma_short", "短期均线"], ["sma_long", "长期均线"],
  ["ema_short", "短期指数均线"], ["ema_long", "长期指数均线"],
  ["momentum_return", "近期涨跌幅"], ["daily_return", "当日涨跌幅"],
  ["rsi", "相对强弱指标（RSI）"], ["zscore_close", "收盘价偏离度（Z 分数）"],
  ["sentiment_score", "新闻情绪得分"], ["unrealized_return", "持仓浮动收益率"],
  ["has_fundamentals", "基本面数据"], ["pe_ttm", "市盈率"], ["pb", "市净率"],
  ["roe", "净资产收益率"], ["debt_ratio", "资产负债率"], ["hold_days", "持有天数"],
  ["has_position", "持仓"], ["has_news", "可用新闻"], ["news_count", "可用新闻条数"],
]);

const SIGNAL_PERCENT_FIELDS = new Set([
  "momentum_return", "daily_return", "unrealized_return", "roe", "debt_ratio", "earnings_yield",
]);

const SIGNAL_OPERATORS = new Map([
  ["gt", ">"], ["gte", "≥"], [">=", "≥"], ["lt", "<"], ["lte", "≤"], ["<=", "≤"],
  ["eq", "="], ["==", "="], ["ne", "≠"], ["!=", "≠"], ["in", "属于"], ["between", "介于"],
]);

function formatSignalValue(value: unknown, field: string): string {
  if (typeof value === "number") {
    return value.toLocaleString("zh-CN", {
      style: SIGNAL_PERCENT_FIELDS.has(field) ? "percent" : "decimal",
      maximumSignificantDigits: 6,
    });
  }
  if (typeof value === "boolean") return value ? "有" : "无";
  if (Array.isArray(value)) return value.map((item) => formatSignalValue(item, field)).join("、");
  if (value == null) return "无数据";
  return String(value);
}

function describeSignalCondition(condition: BacktestSignalCondition, strategyId: string): string {
  const { field, op, actual, target, reference, met } = condition;
  if (strategyId === SENTIMENT_MOMENTUM_ID && field === "sentiment_score" && typeof actual === "number") {
    if (actual > 0) return "新闻偏正面";
    if (actual < 0) return "新闻偏负面";
    return "新闻整体中性";
  }
  const fieldLabel = SIGNAL_FIELDS.get(field) ?? field;
  const actualText = formatSignalValue(actual, field);
  const targetField = reference ?? field;
  const targetText = formatSignalValue(target, targetField);
  const right = reference ? `${SIGNAL_FIELDS.get(reference) ?? reference} ${targetText}` : targetText;
  const prefix = met ? "" : "未满足：";
  if (typeof actual === "boolean" && typeof target === "boolean" && met && ["==", "eq"].includes(op)) {
    return `${fieldLabel}：${actualText}`;
  }
  if (op === "cross_above" || op === "cross_below") {
    const cross = op === "cross_above" ? "上穿" : "下穿";
    const previous = formatSignalValue(condition.previous_actual, field);
    const previousTarget = formatSignalValue(condition.previous_target, targetField);
    return `${prefix}${fieldLabel} ${actualText} ${cross} ${right}（上次有行情时 ${previous} 对 ${previousTarget}）`;
  }
  return `${prefix}${fieldLabel} ${actualText} ${SIGNAL_OPERATORS.get(op) ?? op} ${right}`;
}

const BUILTIN_STRATEGY_COPY = new Map([
  ["cn_mean_reversion_daily", {
    originalName: "CN Daily Mean Reversion (Z-Score + RSI)",
    name: "日频均值回归",
    description: "股价明显低于近期均价或出现超卖时寻找买点，反弹或超买时卖出。",
  }],
  [SENTIMENT_MOMENTUM_ID, {
    originalName: "CN Daily Momentum & News Sentiment",
    name: "日频动量与新闻情绪",
    description: "结合短期走势与模型分析的新闻情绪。需要在「设置」中配置模型连接。",
  }],
  [PRICE_MOMENTUM_ID, {
    originalName: "CN Daily Price Momentum",
    name: "日频价格动量",
    description: "根据近期均线、涨幅和 RSI 判断买卖时机。",
  }],
  ["value_quality_margin_of_safety", {
    originalName: "Value Quality & Margin of Safety",
    name: "价值投资与安全边际",
    description: "筛选估值较低、盈利能力较好、负债可控的股票。",
  }],
]);

function getStrategyCopy(id: string, name?: string) {
  const copy = BUILTIN_STRATEGY_COPY.get(id);
  return copy?.originalName === name ? copy : undefined;
}

function renderBacktestTooltip(
  date: string,
  index: number,
  strategies: BacktestChartStrategy[],
  currency: string,
): HTMLElement {
  const tooltip = document.createElement("div");
  tooltip.className = "backtest-tooltip";
  const title = document.createElement("strong");
  title.textContent = date;
  tooltip.append(title);

  for (const strategy of strategies) {
    const section = document.createElement("section");
    const label = document.createElement("strong");
    label.textContent = strategy.label;
    label.style.color = strategy.color;
    section.append(label);

    const values = strategy.curves.flatMap((curve) => {
      const value = curve.data[index];
      if (value == null) return [];
      return curve.yAxisIndex === 0
        ? [`净值 ${formatNumber(value)} ${currency}`]
        : [`回撤 ${formatPct(value / 100)}`];
    });
    if (values.length) {
      const metrics = document.createElement("p");
      metrics.className = "backtest-tooltip-metrics";
      metrics.textContent = values.join(" · ");
      section.append(metrics);
    }

    const trades = strategy.tradesByDate.get(date);
    if (trades?.length) {
      const list = document.createElement("ul");
      for (const trade of trades) {
        const item = document.createElement("li");
        const side = trade.side === "BUY" ? "买入" : "卖出";
        const details = trade.status === "FILLED"
          ? `${formatNumber(trade.quantity, 0)} 股，成交价 ${formatNumber(trade.price)} ${currency}/股`
          : "未成交";
        const conditions = trade.signal_conditions ?? [];
        const isRule = trade.reason === "buy_rule" || trade.reason === "sell_rule";
        const reason = conditions.length && isRule ? undefined : TRADE_REASONS.get(trade.reason);
        item.textContent = `${side} ${trade.symbol} · ${details}${reason ? ` · ${reason}` : ""}`;
        if (conditions.length) {
          const trigger = trade.signal_reason === "stop_loss" || trade.signal_reason === "take_profit"
            ? ` · ${TRADE_REASONS.get(trade.signal_reason)}` : "";
          const signal = document.createElement("div");
          signal.className = "backtest-tooltip-signal";
          signal.textContent = `${trade.signal_date ? `${trade.signal_date} 收盘信号` : "触发条件"}${trigger}`;
          item.append(signal);
          for (const description of new Set(conditions.map((condition) => describeSignalCondition(condition, strategy.id)))) {
            const line = document.createElement("div");
            line.textContent = description;
            item.append(line);
          }
        }
        list.append(item);
      }
      section.append(list);
    } else {
      const noTrades = document.createElement("p");
      noTrades.textContent = "当日无买卖记录";
      section.append(noTrades);
    }
    tooltip.append(section);
  }
  return tooltip;
}

function isoDaysAgo(days: number): string {
  const dt = new Date();
  dt.setDate(dt.getDate() - days);
  const yyyy = dt.getFullYear();
  const mm = String(dt.getMonth() + 1).padStart(2, "0");
  const dd = String(dt.getDate()).padStart(2, "0");
  return `${yyyy}-${mm}-${dd}`;
}

export default function QuantView() {
  const [strategies, setStrategies] = useState<StrategySpec[]>([]);
  const [selectedIds, setSelectedIds] = useState<string[]>([
    "value_quality_margin_of_safety",
    PRICE_MOMENTUM_ID,
  ]);
  const [symbolsText, setSymbolsText] = useState("000858,601318");
  const [startDate, setStartDate] = useState("2025-04-24");
  const [endDate, setEndDate] = useState("2025-05-15");
  const [capital, setCapital] = useState(100000);
  const [market, setMarket] = useState<"CN" | "US">("CN");
  const [autoFetch, setAutoFetch] = useState(true);

  const [compareRes, setCompareRes] = useState<CompareResult | null>(null);
  const [hiddenCurveIds, setHiddenCurveIds] = useState<string[]>([]);
  const [loading, setLoading] = useState(false);
  const [completedRun, setCompletedRun] = useState<{
    symbols: string; start: string; end: string; capital: number; market: "CN" | "US"; strategies: string[];
  } | null>(null);
  const resultsHeading = useRef<HTMLHeadingElement>(null);
  const [errorMsg, setErrorMsg] = useState("");
  const [statusMsg, setStatusMsg] = useState("");
  const [backtestNews, setBacktestNews] = useState<{ items: BacktestNewsItem[]; start: string; end: string } | null>(null);
  const newsHeading = useRef<HTMLHeadingElement>(null);

  const chartElRef = useRef<HTMLDivElement | null>(null);
  const chartInstRef = useRef<echarts.ECharts | null>(null);

  const runComparison = useCallback(
    async (
      stratIds: string[],
      symsRaw: string,
      sDate: string,
      eDate: string,
      initCap: number,
      mkt: "CN" | "US",
      shouldAutoFetch = true,
      analyzeNews = true
    ) => {
      const syms = symsRaw
        .split(",")
        .map((s) => s.trim().toUpperCase())
        .filter(Boolean);
      if (stratIds.length === 0 || syms.length === 0) {
        setErrorMsg("请至少选择 1 个策略并输入 1 个股票代码。");
        return;
      }
      if (!sDate || !eDate) {
        setErrorMsg("请同时选择回测开始日期与结束日期。");
        return;
      }
      if (sDate > eDate) {
        setErrorMsg(`开始日期 (${sDate}) 不能晚于结束日期 (${eDate})。`);
        return;
      }
      setLoading(true);
      setErrorMsg("");
      setStatusMsg("");
      setBacktestNews(null);
      try {
        const cmp = await apiJson<CompareResult>("/api/quant/compare", {
          method: "POST",
          body: JSON.stringify({
            strategy_ids: stratIds,
            symbols: syms,
            start_date: sDate,
            end_date: eDate,
            initial_capital: initCap,
            market: mkt,
            auto_fetch: shouldAutoFetch,
            analyze_news: analyzeNews && mkt === "CN" && stratIds.includes(SENTIMENT_MOMENTUM_ID),
          }),
        });
        setCompletedRun({ symbols: syms.join(","), start: sDate, end: eDate, capital: initCap, market: mkt, strategies: stratIds });
        setCompareRes(cmp);
        if (cmp.news_items) setBacktestNews({ items: cmp.news_items, start: sDate, end: eDate });
        setHiddenCurveIds([]);
        const notices: string[] = [];
        if (cmp.auto_fetched_symbols && cmp.auto_fetched_symbols.length > 0) {
          notices.push(`已为 ${cmp.auto_fetched_symbols.join("、")} 联网补充所选区间的日线。`);
        }
        const news = cmp.news_analysis;
        if (news) {
          if (news.fetched) notices.push(`已按回测日期补齐 ${news.fetched} 条历史新闻。`);
          if (news.fetch_errors) notices.push(`${news.fetch_errors} 只股票的历史新闻搜索暂不可用。`);
          if (news.analyzed) notices.push(`本次批量分析了 ${news.analyzed} 条新闻。`);
          if (news.cached) notices.push(`复用了 ${news.cached} 条模型分析结果。`);
          if (news.status === "unavailable") notices.push("本次模型情绪分析暂不可用。");
          if (news.excluded) notices.push(`${news.excluded} 条新闻缺少可用的模型标签，已跳过。`);
        }
        const coverage = cmp.results[SENTIMENT_MOMENTUM_ID]?.assumptions?.model_news_coverage;
        if (coverage) {
          notices.push(`有可用模型情绪的股票交易日为 ${coverage.days_with_labels}/${coverage.days_checked}。`);
        }
        for (const [id, reason] of Object.entries(cmp.skipped_strategies ?? {})) {
          const name = BUILTIN_STRATEGY_COPY.get(id)?.name ?? id;
          notices.push(`${name}已跳过。${reason}`);
        }
        setStatusMsg(notices.join(" "));
      } catch (err) {
        setErrorMsg(err instanceof Error ? err.message : "策略回测失败");
        if (err instanceof ApiError && err.payload && typeof err.payload === "object" && "news_items" in err.payload
            && Array.isArray(err.payload.news_items)) {
          setBacktestNews({ items: err.payload.news_items, start: sDate, end: eDate });
        }
      } finally {
        setLoading(false);
      }
    },
    []
  );

  useEffect(() => {
    const bootstrap = async () => {
      try {
        const res = await apiJson<{ strategies: StrategySpec[] }>("/api/quant/strategies");
        const list = res.strategies || [];
        setStrategies(list);
        const defaultIds = list
          .filter((s) =>
            ["value_quality_margin_of_safety", PRICE_MOMENTUM_ID].includes(
              s.strategy_id
            )
          )
          .map((s) => s.strategy_id);
        const idsToRun =
          defaultIds.length > 0 ? defaultIds : list.slice(0, 2).map((s) => s.strategy_id);
        setSelectedIds(idsToRun);
        if (idsToRun.length > 0) {
          await runComparison(
            idsToRun,
            "000858,601318",
            "2025-04-24",
            "2025-05-15",
            100000,
            "CN",
            true,
            false
          );
        }
      } catch (err) {
        setErrorMsg(err instanceof Error ? err.message : "策略列表加载失败");
      }
    };
    void bootstrap();
  }, [runComparison]);

  // Initialize the ECharts instance with ResizeObserver
  useEffect(() => {
    const el = chartElRef.current;
    if (!el) return;
    const chart = echarts.init(el);
    chartInstRef.current = chart;
    const ro = new ResizeObserver(() => {
      chart.resize();
    });
    ro.observe(el);
    return () => {
      ro.disconnect();
      chart.dispose();
      chartInstRef.current = null;
    };
  }, []);

  const { dates, curves, chartStrategies } = useMemo(() => {
    const eqRows = Array.isArray(compareRes?.aligned_equity_curves)
      ? compareRes.aligned_equity_curves
      : [];
    const ddRows = Array.isArray(compareRes?.aligned_drawdown_curves)
      ? compareRes.aligned_drawdown_curves
      : [];
    const stratKeys = compareRes?.strategy_ids || [];
    const strategyNames = stratKeys.map((id) => {
      const name = compareRes?.results?.[id]?.strategy_name;
      return getStrategyCopy(id, name)?.name ?? (name || id);
    });
    const dates = eqRows.map((p) => String(p.date));

    const chartStrategies = stratKeys.map((sid, idx): BacktestChartStrategy => {
      const color = SERIES_COLORS[idx % SERIES_COLORS.length];
      const name = strategyNames[idx];
      const label = strategyNames.indexOf(name) === strategyNames.lastIndexOf(name) ? name : `${name}（${sid}）`;
      const equity: BacktestCurve = {
        id: `${sid}:equity`,
        name: `${label} 净值`,
        type: "line",
        smooth: true,
        showSymbol: false,
        yAxisIndex: 0,
        lineStyle: { width: 2.2, color },
        itemStyle: { color },
        data: eqRows.map((p) => {
          if (p[sid] == null) return null;
          const val = Number(p[sid]);
          return Number.isFinite(val) ? Number(val.toFixed(2)) : null;
        }),
      };
      const curves = [equity];
      if (ddRows.length > 0) {
        curves.push({
          id: `${sid}:drawdown`,
          name: `${label} 回撤`,
          type: "line",
          yAxisIndex: 1,
          showSymbol: false,
          lineStyle: { width: 1.6, type: "dashed", color },
          itemStyle: { color },
          data: ddRows.map((p) => {
            if (p[sid] == null) return null;
            const val = Number(p[sid]);
            return Number.isFinite(val) ? Number((val * 100).toFixed(2)) : null;
          }),
        });
      }
      const tradesByDate = new Map<string, BacktestTrade[]>();
      for (const trade of compareRes?.results?.[sid]?.trades ?? []) {
        const trades = tradesByDate.get(trade.date);
        if (trades) trades.push(trade);
        else tradesByDate.set(trade.date, [trade]);
      }
      return { id: sid, label, color, curves, tradesByDate };
    });
    return { dates, chartStrategies, curves: chartStrategies.flatMap((strategy) => strategy.curves) };
  }, [compareRes]);

  const currency = compareRes?.market === "US" ? "美元" : "元";
  useEffect(() => {
    const chart = chartInstRef.current;
    if (!chart) return;

    const visibleStrategies = chartStrategies
      .map((strategy) => ({ ...strategy, curves: strategy.curves.filter((curve) => !hiddenCurveIds.includes(curve.id)) }))
      .filter((strategy) => strategy.curves.length > 0);
    chart.setOption(
      {
        animation: false,
        backgroundColor: "transparent",
        textStyle: { fontFamily: "system-ui, sans-serif" },
        tooltip: {
          ...chartTheme.tooltip,
          trigger: "axis",
          renderMode: "html",
          confine: true,
          enterable: true,
          formatter: (params) => {
            const point = Array.isArray(params) ? params[0] : params;
            if (!point) return "";
            const date = dates[point.dataIndex];
            return date ? renderBacktestTooltip(date, point.dataIndex, visibleStrategies, currency) : "";
          },
        } satisfies TooltipComponentOption,
        grid: { left: 58, right: 54, top: 30, bottom: 28 },
        xAxis: {
          type: "category",
          data: dates,
          axisLabel: { color: chartTheme.muted, fontSize: 11 },
          axisLine: { lineStyle: { color: chartTheme.border } },
        },
        yAxis: [
          {
            type: "value",
            name: "净值",
            scale: true,
            nameTextStyle: { color: chartTheme.muted, fontSize: 11 },
            axisLabel: { color: chartTheme.muted, fontSize: 11 },
            splitLine: { lineStyle: { color: chartTheme.grid } },
          },
          {
            type: "value",
            name: "回撤%",
            nameTextStyle: { color: chartTheme.muted, fontSize: 11 },
            axisLabel: { color: chartTheme.muted, fontSize: 11 },
            splitLine: { show: false },
          },
        ],
        series: visibleStrategies.flatMap((strategy) => strategy.curves),
      },
      true
    );
  }, [chartStrategies, currency, dates, hiddenCurveIds]);

  const toggleStrategy = (sid: string) => {
    setSelectedIds((prev) =>
      prev.includes(sid) ? prev.filter((x) => x !== sid) : [...prev, sid]
    );
  };

  const applyDatePreset = (nextStart: string, nextEnd: string) => {
    setStartDate(nextStart);
    setEndDate(nextEnd);
    void runComparison(
      selectedIds,
      symbolsText,
      nextStart,
      nextEnd,
      capital,
      market,
      autoFetch
    );
  };

  const handleRunSubmit = (e: FormEvent) => {
    e.preventDefault();
    void runComparison(
      selectedIds,
      symbolsText,
      startDate,
      endDate,
      capital,
      market,
      autoFetch
    );
  };

  const handleMarketChange = (nextMkt: "CN" | "US") => {
    setMarket(nextMkt);
    const trimmed = symbolsText.trim().toUpperCase();
    if (nextMkt === "US" && trimmed === "000858,601318") {
      setSymbolsText("AAPL,MSFT");
    } else if (nextMkt === "CN" && trimmed === "AAPL,MSFT") {
      setSymbolsText("000858,601318");
    }
  };

  const eqCount = Array.isArray(compareRes?.aligned_equity_curves)
    ? compareRes.aligned_equity_curves.length
    : 0;
  const activeStart =
    eqCount > 0 ? String(compareRes!.aligned_equity_curves[0].date) : compareRes?.start_date || startDate;
  const activeEnd =
    eqCount > 0
      ? String(compareRes!.aligned_equity_curves[eqCount - 1].date)
      : compareRes?.end_date || endDate;

  const resultIsPrevious = completedRun && (
    loading || Boolean(errorMsg) || completedRun.start !== startDate || completedRun.end !== endDate ||
    completedRun.market !== market || completedRun.capital !== capital ||
    completedRun.symbols !== symbolsText.split(",").map((symbol) => symbol.trim().toUpperCase()).filter(Boolean).join(",") ||
    completedRun.strategies.join(",") !== selectedIds.join(",")
  );

  const styleNames: Record<string, string> = {
    value: "价值投资", quant_daily: "日频量化", sentiment_hybrid: "情绪混合",
  };

  const datePresets = [
    { label: "静态演示 (25/04-05)", start: "2025-04-24", end: "2025-05-15" },
    { label: "近 1 月", start: isoDaysAgo(30), end: isoDaysAgo(0) },
    { label: "近 3 月", start: isoDaysAgo(90), end: isoDaysAgo(0) },
    { label: "近 6 月", start: isoDaysAgo(180), end: isoDaysAgo(0) },
    { label: "近 1 年", start: isoDaysAgo(365), end: isoDaysAgo(0) },
  ];

  const newsLink = Boolean(backtestNews?.items.length) && (
    <button className="news-results-link" type="button" onClick={() => newsHeading.current?.focus()}>
      查看下方的回测新闻
    </button>
  );
  const sortedNews = backtestNews?.items.slice().sort((a, b) => Number(Boolean(b.sentiment)) - Number(Boolean(a.sentiment))) ?? [];
  const missingBars = Object.entries(compareRes?.missing_bar_sessions ?? {});
  const skippedSymbols = compareRes?.skipped_symbols ?? [];
  const barCoverageMessages = [];
  if (missingBars.length) {
    const gaps = missingBars.map(([symbol, days]) => `${symbol} 缺 ${days} 个交易日`).join("、");
    barCoverageMessages.push(`${gaps}。这些股票的回测仅使用已有日线。`);
  }
  if (skippedSymbols.length) {
    barCoverageMessages.push(`${skippedSymbols.join("、")} 在所选区间没有可用日线，已跳过。`);
  }
  if (compareRes?.estimated_bar_calendar) {
    barCoverageMessages.push("部分日期超出交易日历覆盖范围，缺失天数按工作日估算。");
  }

  return (
    <div className="terminal-split quant-page">
      <aside className="panel setup-panel flow" aria-label="回测配置">
        <div className="panel-heading"><h2>回测配置</h2>
          <button type="button" className="btn-mini mobile-jump"
            onClick={() => resultsHeading.current?.focus()}>查看结果</button>
        </div>
        <div className="checkbox-row strategy-list" role="group" aria-label="对比策略">
          {strategies.map((st) => {
            const copy = getStrategyCopy(st.strategy_id, st.name);
            const nameId = `quant-strategy-name-${st.strategy_id}`;
            const descriptionId = `quant-strategy-description-${st.strategy_id}`;
            return (
              <label key={st.strategy_id} className="checkbox-pill">
                <input
                  type="checkbox"
                  aria-labelledby={nameId}
                  aria-describedby={copy ? descriptionId : undefined}
                  checked={selectedIds.includes(st.strategy_id)}
                  onChange={() => toggleStrategy(st.strategy_id)}
                />
                <span className="strategy-copy">
                  <span id={nameId}>{copy?.name ?? st.name}</span>
                  {copy && <small id={descriptionId}>{copy.description}</small>}
                </span>
              </label>
            );
          })}
        </div>

      {market === "CN" && selectedIds.includes(SENTIMENT_MOMENTUM_ID) && (
        <p className="muted">新闻策略会按所选股票和回测日期自动搜索缺失的历史新闻。请在<a href="#settings">「设置」</a>中配置模型连接和 API Key。
          系统复用模型标签，每次回测最多分析 20 条新新闻。缺少可用标签的日期会跳过情绪判断。</p>
      )}

      <form onSubmit={handleRunSubmit} className="setup-form">
        <label className="field wide"><span>标的代码</span>
        <input
          className="input"
          value={symbolsText}
          onChange={(e) => setSymbolsText(e.target.value)}
          placeholder="回测标的逗号分隔，如 000858,601318"
          aria-label="回测标的列表"
        /></label>
        <label className="field"><span>市场</span>
        <select
          className="select"
          value={market}
          onChange={(e) => handleMarketChange(e.target.value === "US" ? "US" : "CN")}
          aria-label="回测市场"
        >
          <option value="CN">A股 (CN)</option>
          <option value="US">美股 (US)</option>
        </select></label>
        <label className="date-field">
          <span>开始</span>
          <input
            className="input"
            type="date"
            data-testid="quant-start-date"
            value={startDate}
            onInput={(e) => setStartDate(e.currentTarget.value)}
            aria-label="回测开始日期"
          />
        </label>
        <label className="date-field">
          <span>结束</span>
          <input
            className="input"
            type="date"
            data-testid="quant-end-date"
            value={endDate}
            onInput={(e) => setEndDate(e.currentTarget.value)}
            aria-label="回测结束日期"
          />
        </label>
        <label className="field"><span>初始资金</span>
        <input
          className="input"
          required
          type="number"
          min={1000}
          step="any"
          value={Number.isNaN(capital) ? "" : capital}
          onChange={(e) => setCapital(e.target.value === "" ? NaN : Number(e.target.value))}
          aria-label="初始资金"
        /></label>
        <label className="checkbox-pill wide" title="若本地 DuckDB 尚未缓存该时间段行情，自动按需从 AkShare / yfinance 拉取">
          <input
            type="checkbox"
            checked={autoFetch}
            onChange={(e) => setAutoFetch(e.target.checked)}
          />
          <span>缺失区间自动补齐行情</span>
        </label>
        <button type="submit" className="btn wide" disabled={loading}>
          {loading ? "回测计算中..." : "运行多策略回测对比"}
        </button>
      </form>

      <div className="preset-row">
        <span className="muted">快捷回测</span>
        {datePresets.map((p) => {
          const isActive = startDate === p.start && endDate === p.end;
          return (
            <button
              key={p.label}
              type="button"
              disabled={loading || !Number.isFinite(capital) || capital < 1000}
              aria-pressed={isActive}
              className={`btn-chip${isActive ? " active" : ""}`}
              onClick={() => applyDatePreset(p.start, p.end)}
            >
              {p.label}
            </button>
          );
        })}
      </div>

      </aside>
      <div className="results-column flow" aria-label="回测结果">
      {(statusMsg || (!errorMsg && newsLink)) && <div className="ok-banner" role="status">{statusMsg} {newsLink}</div>}
      {errorMsg && <div className="err" role="alert">{errorMsg} {newsLink}</div>}
      {resultIsPrevious && completedRun && (
        <p className="result-notice" role="status">
          显示上次回测：{completedRun.symbols} · {completedRun.start} 至 {completedRun.end} · {formatNumber(completedRun.capital)}
        </p>
      )}
      {barCoverageMessages.length > 0 && (
        <div className="info-banner" role="status">{barCoverageMessages.join(" ")}</div>
      )}

      <div className="card" id="quant-chart">
        <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 8, flexWrap: "wrap", marginBottom: 10 }}>
          <h2 ref={resultsHeading} tabIndex={-1} className="card-title" style={{ margin: 0 }}>净值与回撤</h2>
          <span className="muted" data-testid="quant-active-range">
            {eqCount > 0 ? `实际区间：${activeStart} ~ ${activeEnd}（${eqCount} 个交易日）` : "暂无交易日数据"}
          </span>
        </div>
        <p className="chart-note muted" id="quant-chart-description">
          <strong>净值（左轴，实线）</strong>是账户现金加上持仓市值。<strong>回撤（右轴，虚线）</strong>是净值比截至当天的最高点低了百分之多少。
          点击下方图例按钮可显示或隐藏对应曲线。
          悬停在日期上可查看各策略当日的模拟交易记录。
        </p>
        {curves.length > 0 && (
          <div className="backtest-legend" role="group" aria-label="回测曲线图例">
            {curves.map((curve) => (
              <button
                className="btn-chip"
                key={curve.id}
                type="button"
                aria-controls="quant-backtest-plot"
                aria-pressed={!hiddenCurveIds.includes(curve.id)}
                onClick={() => setHiddenCurveIds((ids) =>
                  ids.includes(curve.id) ? ids.filter((id) => id !== curve.id) : [...ids, curve.id]
                )}
              >
                <span aria-hidden="true" className="curve-swatch" data-drawdown={curve.yAxisIndex === 1}
                  style={{ borderColor: curve.itemStyle.color }} />
                <span>{curve.name}</span>
              </button>
            ))}
          </div>
        )}
        <div className="chart-frame">
          <div id="quant-backtest-plot" ref={chartElRef} data-testid="backtest-chart" className="chart-box" role="img"
            aria-label="策略净值与回撤图" aria-describedby="quant-chart-description" />
          {!compareRes && <div className="chart-empty">{loading ? "正在计算回测" : "运行回测后查看净值与回撤"}</div>}
          {curves.length > 0 && hiddenCurveIds.length === curves.length && (
            <div className="chart-empty">点击上方图例按钮恢复曲线</div>
          )}
        </div>
      </div>

      <div className="card" id="quant-performance">
        <h3 className="card-title">策略绩效</h3>
        <div className="table-wrap" tabIndex={0} role="region" aria-label="策略绩效表">
          <table className="data-table numeric-after-two">
            <thead>
              <tr>
                <th>策略</th>
                <th>风格</th>
                <th>总收益</th>
                <th>年化CAGR</th>
                <th>夏普</th>
                <th>最大回撤</th>
                <th>胜率</th>
                <th>95% VaR</th>
              </tr>
            </thead>
            <tbody>
              {Object.values(compareRes?.results || {}).length === 0 ? (
                <tr>
                  <td colSpan={8} className="muted">
                    暂无对比结果
                  </td>
                </tr>
              ) : (
                Object.values(compareRes?.results || {}).map((r) => (
                  <tr key={r.strategy_id}>
                    <td>{getStrategyCopy(r.strategy_id, r.strategy_name)?.name ?? (r.strategy_name || r.strategy_id)}</td>
                    <td>{styleNames[r.style] ?? r.style}</td>
                    <td
                      className={
                        (r.metrics.total_return ?? 0) >= 0 ? "pos-num" : "neg-num"
                      }
                    >
                      {formatPct(r.metrics.total_return)}
                    </td>
                    <td>{formatPct(r.metrics.cagr)}</td>
                    <td>{formatNumber(r.metrics.sharpe_ratio)}</td>
                    <td className="neg-num">{formatPct(r.metrics.max_drawdown)}</td>
                    <td>{formatPct(r.metrics.win_rate)}</td>
                    <td>{formatPct(r.metrics.var_95)}</td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
        </div>
        <dl className="performance-definitions" aria-label="策略绩效指标说明">
          <div>
            <dt>年化 CAGR</dt>
            <dd>按一年 252 个交易日，将回测收益折算成每年的复利增长率。</dd>
          </div>
          <div>
            <dt>夏普</dt>
            <dd>衡量每单位波动换来的超额收益，默认以年化 2% 的无风险收益率为参照。</dd>
          </div>
          <div>
            <dt>胜率</dt>
            <dd>在有已实现盈亏的卖出成交中，盈利成交所占的比例。</dd>
          </div>
          <div>
            <dt>95% VaR</dt>
            <dd>用历史净值估算单日亏损门槛。例如 2% 表示最差约 5% 的交易日跌幅约为 2% 或更大。</dd>
          </div>
        </dl>
      </div>
      {backtestNews && (
        <section className="card" aria-labelledby="quant-news-heading">
          <h3 className="card-title" id="quant-news-heading" tabIndex={-1} ref={newsHeading}>
            回测新闻与情绪（{backtestNews.items.length}）
          </h3>
          <p className="muted">
            {backtestNews.start} 至 {backtestNews.end}
            {backtestNews.items.some((item) => item.published_at && item.published_at.slice(0, 10) < backtestNews.start)
              && " · 含回测开始前的回看新闻"}
          </p>
          <div className="list-scroll" tabIndex={0} role="region" aria-label="回测新闻列表">
            {backtestNews.items.length === 0 && <div className="muted">本次回测没有找到新闻。</div>}
            {sortedNews.map((item) => (
              <NewsRow key={item.event_id} news={item} showSymbol emptySentimentLabel="已跳过"
                analysisNote={[item.fetched ? "本次联网补齐" : "", NEWS_ANALYSIS_NOTES[item.analysis_status]].filter(Boolean).join(" · ")} />
            ))}
          </div>
        </section>
      )}
      </div>
    </div>
  );
}
