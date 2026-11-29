import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";
import * as echarts from "../terminalCharts";
import {
  apiJson,
  formatNumber,
  type PaperAccountResponse,
  type PaperFeeSettings,
} from "../api";
import { chartTheme } from "../chartTheme";
import TradingDatePicker from "./TradingDatePicker";

type PaperAction = "order" | "advance" | "reset" | "fees";

const defaultInitialCapital = 100_000;
const maxInitialCapital = 1e12;

const feeFields = [
  { key: "slippage_bps", label: "滑点（基点）", scale: 1, max: 10000 },
  { key: "cn_commission_rate", label: "A 股佣金率（%）", scale: 100, max: 100 },
  { key: "cn_min_commission", label: "A 股最低佣金（元）", scale: 1, max: 1e12 },
  { key: "cn_transfer_rate", label: "A 股过户费率（%）", scale: 100, max: 100 },
  { key: "cn_stamp_duty_rate", label: "A 股卖出印花税率（%）", scale: 100, max: 100 },
  { key: "us_commission_rate", label: "美股佣金率（%）", scale: 100, max: 100 },
  { key: "us_min_commission", label: "美股最低佣金（账户币种）", scale: 1, max: 1e12 },
  { key: "us_per_share_fee", label: "美股每股费用（账户币种）", scale: 1, max: 1e12 },
] as const;

export default function PaperView() {
  const [account, setAccount] = useState<PaperAccountResponse | null>(null);
  const [initialLoading, setInitialLoading] = useState(true);
  const [submitting, setSubmitting] = useState(false);

  const [symbol, setSymbol] = useState("000858");
  const [market, setMarket] = useState<"CN" | "US">("CN");
  const [side, setSide] = useState<"BUY" | "SELL">("BUY");
  const [orderType, setOrderType] = useState<"market" | "limit">("market");
  const [quantity, setQuantity] = useState(100);
  const [limitPrice, setLimitPrice] = useState("");
  const [selectedAdvanceDate, setSelectedAdvanceDate] = useState<string | null>(null);
  const [resetDate, setResetDate] = useState("");
  const [resetCapital, setResetCapital] = useState(String(defaultInitialCapital));
  const [resetOpen, setResetOpen] = useState(false);
  const [feeEdits, setFeeEdits] = useState<Partial<Record<keyof PaperFeeSettings, string>>>({});

  const [feedback, setFeedback] = useState<{ action: PaperAction; ok: boolean; msg: string } | null>(null);
  const [accountError, setAccountError] = useState("");
  const portfolioHeading = useRef<HTMLHeadingElement>(null);

  const resetDialog = useRef<HTMLDialogElement>(null);
  const pnlElRef = useRef<HTMLDivElement | null>(null);
  const pnlChartRef = useRef<echarts.ECharts | null>(null);
  const currentDate = account?.current_date || "";
  const savedFees = account?.fee_settings;
  const marketToday = account?.market_today?.[market];
  const holdingMarkets = account?.positions.map((position) => position.market) ?? [];
  const advanceMaxDate = holdingMarkets.length && account?.market_today
    ? (holdingMarkets.includes("US") ? account.market_today.US : account.market_today.CN)
    : marketToday;
  const nextTradeDate = account?.next_trade_dates?.[market];
  const advanceDate = selectedAdvanceDate ?? nextTradeDate ?? "";
  const canAdvance = Boolean(nextTradeDate && advanceDate > currentDate && (!advanceMaxDate || advanceDate <= advanceMaxDate));
  const beyondMarketToday = Boolean(marketToday && currentDate > marketToday);
  const initialCapital = Number(resetCapital);
  const validInitialCapital = initialCapital >= 0.01 && initialCapital <= maxInitialCapital
    && Number(initialCapital.toFixed(2)) === initialCapital;

  const fetchAccount = useCallback(async () => {
    try {
      const data = await apiJson<PaperAccountResponse>("/api/paper/account");
      setAccount(data);
      setAccountError("");
      setSelectedAdvanceDate(null);
    } catch (err) {
      setAccountError(err instanceof Error ? err.message : "模拟账户加载失败");
    } finally {
      setInitialLoading(false);
    }
  }, []);

  useEffect(() => {
    void fetchAccount();
  }, [fetchAccount]);

  useEffect(() => {
    const el = pnlElRef.current;
    if (!el) return;
    const chart = echarts.init(el);
    pnlChartRef.current = chart;
    const ro = new ResizeObserver(() => {
      chart.resize();
    });
    ro.observe(el);
    return () => {
      ro.disconnect();
      chart.dispose();
      pnlChartRef.current = null;
    };
  }, []);

  useEffect(() => {
    const chart = pnlChartRef.current;
    if (!chart) return;
    const history = account?.equity_history || [];
    const dates =
      history.length > 0
        ? history.map((h) => h.trade_date || h.date || account?.current_date || "当前")
        : account ? [account.current_date || "初始"] : [];
    const equities =
      history.length > 0
        ? history.map((h) => Number((h.total_equity ?? 0).toFixed(2)))
        : account ? [Number((account.total_equity ?? 0).toFixed(2))] : [];
    const pnls =
      history.length > 0
        ? history.map((h) =>
            Number(((h.realized_pnl ?? 0) + (h.unrealized_pnl ?? 0)).toFixed(2))
          )
        : account ? [Number((account.total_pnl ?? 0).toFixed(2))] : [];

    chart.setOption(
      {
        animation: false,
        backgroundColor: "transparent",
        textStyle: { fontFamily: "system-ui, sans-serif" },
        color: [chartTheme.accent, chartTheme.up],
        tooltip: { ...chartTheme.tooltip, trigger: "axis" },
        legend: {
          top: 6,
          data: [
            { name: "总权益" },
            { name: "累计盈亏", icon: "rect", itemStyle: { color: chartTheme.benchmark } },
          ],
          textStyle: { color: chartTheme.text, fontSize: 11 },
        },
        grid: { left: 62, right: 54, top: 40, bottom: 26 },
        xAxis: {
          type: "category",
          data: dates,
          axisLabel: { color: chartTheme.muted, fontSize: 11 },
        },
        yAxis: [
          {
            type: "value",
            name: "总资产",
            scale: true,
            nameTextStyle: { color: chartTheme.muted, fontSize: 11 },
            axisLabel: { color: chartTheme.muted, fontSize: 11 },
            splitLine: { lineStyle: { color: chartTheme.grid } },
          },
          {
            type: "value",
            name: "累计盈亏",
            nameTextStyle: { color: chartTheme.muted, fontSize: 11 },
            axisLabel: { color: chartTheme.muted, fontSize: 11 },
            splitLine: { show: false },
          },
        ],
        series: [
          {
            name: "总权益",
            type: "line",
            smooth: true,
            yAxisIndex: 0,
            lineStyle: { width: 2.2, color: chartTheme.accent },
            itemStyle: { color: chartTheme.accent },
            data: equities,
          },
          {
            name: "累计盈亏",
            type: "bar",
            yAxisIndex: 1,
            itemStyle: {
              color: (params: { value: number }) =>
                Number(params.value) >= 0 ? chartTheme.upFill : chartTheme.downFill,
            },
            data: pnls,
          },
        ],
      },
      true
    );
  }, [account]);

  const handleOrder = async (e: FormEvent) => {
    e.preventDefault();
    const cleanSym = symbol.trim().toUpperCase();
    if (!cleanSym) {
      setFeedback({ action: "order", ok: false, msg: "请输入交易标的代码。" });
      return;
    }
    if (!Number.isInteger(quantity) || quantity <= 0) {
      setFeedback({ action: "order", ok: false, msg: "下单数量必须为正整数。" });
      return;
    }
    if (market === "CN" && side === "BUY" && quantity % 100 !== 0) {
      setFeedback({
        action: "order",
        ok: false,
        msg: "A股规则校验拦截：买入数量必须为 100 股（1手）的整数倍。",
      });
      return;
    }
    setSubmitting(true);
    setFeedback(null);
    try {
      const payload: Record<string, unknown> = {
        symbol: cleanSym,
        side,
        quantity,
        order_type: orderType,
        market,
      };
      if (account?.current_date) {
        payload.trade_date = account.current_date;
      }
      if (orderType === "limit" && limitPrice.trim()) {
        payload.limit_price = Number(limitPrice);
      }
      const res = await apiJson<{
        accepted?: boolean;
        status?: string;
        reason?: string;
        reject_reason?: string;
        fill_price?: number;
        commission?: number;
        transfer_fee?: number;
        stamp_duty?: number;
      }>("/api/paper/order", {
        method: "POST",
        body: JSON.stringify(payload),
      });
      if (res.accepted) {
        setFeedback({
          action: "order",
          ok: true,
          msg: `成交成功 (${cleanSym} ${side} ${quantity}股 @ ${formatNumber(res.fill_price)}，佣金 ${formatNumber(res.commission)}，过户费 ${formatNumber(res.transfer_fee)}，印花税 ${formatNumber(res.stamp_duty)})`,
        });
      } else {
        setFeedback({
          action: "order",
          ok: false,
          msg: `订单被规则拦截 (${res.status || "REJECTED"}): ${res.reason || res.reject_reason || "不符合交易规则"}`,
        });
      }
      await fetchAccount();
    } catch (err) {
      setFeedback({
        action: "order",
        ok: false,
        msg: err instanceof Error ? err.message : "模拟下单失败",
      });
    } finally {
      setSubmitting(false);
    }
  };

  const handleAdvanceDay = async () => {
    if (!canAdvance) return;
    setSubmitting(true);
    setFeedback(null);
    try {
      const { current_date: newDate } = await apiJson<Pick<PaperAccountResponse, "current_date">>("/api/paper/advance-day", {
        method: "POST",
        body: JSON.stringify({ new_date: advanceDate, market }),
      });
      setFeedback({
        action: "advance",
        ok: true,
        msg: newDate === advanceDate
          ? `交易日已推进至 ${newDate}。`
          : `已跳过休市日，交易日推进至 ${newDate}。`,
      });
      await fetchAccount();
    } catch (err) {
      setFeedback({
        action: "advance",
        ok: false,
        msg: err instanceof Error ? err.message : "推进交易日失败",
      });
    } finally {
      setSubmitting(false);
    }
  };

  const handleReset = async () => {
    setSubmitting(true);
    setFeedback(null);
    try {
      const reset = await apiJson<Pick<PaperAccountResponse, "current_date" | "initial_capital">>("/api/paper/reset", {
        method: "POST",
        body: JSON.stringify({ initial_capital: initialCapital, market, initial_date: resetDate || undefined }),
      });
      setFeedback({ action: "reset", ok: true, msg: `模拟账户已重置，起始交易日为 ${reset.current_date}，初始资金为 ¥${formatNumber(reset.initial_capital)}。` });
      await fetchAccount();
    } catch (err) {
      setFeedback({
        action: "reset",
        ok: false,
        msg: err instanceof Error ? err.message : "账户重置失败",
      });
    } finally {
      setSubmitting(false);
    }
  };

  const handleSaveFees = async (event: FormEvent) => {
    event.preventDefault();
    const updates: Partial<PaperFeeSettings> = {};
    for (const { key, scale } of feeFields) {
      const value = feeEdits[key];
      if (value !== undefined) updates[key] = Number(value) / scale;
    }
    setSubmitting(true);
    setFeedback(null);
    try {
      const feeSettings = await apiJson<PaperFeeSettings>("/api/paper/fees", {
        method: "PATCH",
        body: JSON.stringify(updates),
      });
      setAccount((previous) => previous && { ...previous, fee_settings: feeSettings });
      setFeeEdits({});
      setFeedback({ action: "fees", ok: true, msg: "费用设置已保存，将用于后续模拟订单。" });
    } catch (err) {
      setFeedback({ action: "fees", ok: false, msg: err instanceof Error ? err.message : "费用设置保存失败。" });
    } finally {
      setSubmitting(false);
    }
  };

  const positions = account?.positions || [];
  const renderFeedback = (action: PaperAction) => feedback?.action === action && (
    <div className={feedback.ok ? "ok-banner" : "err"} role={feedback.ok ? "status" : "alert"}>
      {feedback.msg}
    </div>
  );
  const pnlClass = (value: number | undefined) => value == null || value === 0 ? undefined : value > 0 ? "pos-num" : "neg-num";

  return (
    <div className="paper-page flow">
      <section className="panel account-summary">
        <div className="panel-heading">
          <h2>账户总览</h2>
          <button type="button" className="btn-mini mobile-jump"
            onClick={() => portfolioHeading.current?.focus()}>查看权益与持仓</button>
          <span className="text-badge">模拟账户</span>
        </div>
        <p className="muted account-reset-note">
          在「账户管理」中选择「重置账户」，可以修改<strong>初始资金</strong>和<strong>起始交易日</strong>。确认重置后会清空持仓、委托、成交和净值历史。
        </p>
        {accountError && (
          <div className="err" role="alert">账户刷新失败：{accountError}{account && "。当前显示上次账户数据。"}
            <button type="button" className="btn-mini" disabled={submitting} onClick={() => void fetchAccount()}>重试</button>
          </div>
        )}
      <div className="kpi-grid account-metrics">
        <div className="kpi-card">
          <div className="kpi-label">账户总资产</div>
          <div className="kpi-val">¥{formatNumber(account?.total_equity)}</div>
          {account && <small className="muted">初始资金 ¥{formatNumber(account.initial_capital)}</small>}
        </div>
        <div className="kpi-card">
          <div className="kpi-label">当前模拟交易日</div>
          <div className="kpi-val">{account?.current_date || "—"}</div>
        </div>
        <div className="kpi-card">
          <div className="kpi-label">可用现金</div>
          <div className="kpi-val">¥{formatNumber(account?.cash)}</div>
        </div>
        <div className="kpi-card">
          <div className="kpi-label">持仓市值</div>
          <div className="kpi-val">¥{formatNumber(account?.market_value)}</div>
        </div>
        <div className="kpi-card">
          <div className="kpi-label">已实现 / 浮动盈亏</div>
          <div className="kpi-val pnl-breakdown">
            <span className={pnlClass(account?.realized_pnl)}>{formatNumber(account?.realized_pnl)}</span>
            {" / "}
            <span className={pnlClass(account?.unrealized_pnl)}>{formatNumber(account?.unrealized_pnl)}</span>
          </div>
        </div>
      </div>

      </section>
      <div className="terminal-split paper-split">
        <aside className="panel setup-panel flow" aria-label="交易操作">
          <div className="panel-heading"><h2>模拟下单</h2></div>
      <form onSubmit={handleOrder} noValidate className="setup-form">
        <label className="field"><span>标的代码</span>
        <input
          className="input"
          value={symbol}
          onChange={(e) => setSymbol(e.target.value)}
          placeholder="代码 000858"
          aria-label="下单代码"
        />
        </label>
        <label className="field"><span>市场</span>
        <select
          className="select"
          value={market}
          onChange={(e) => {
            setMarket(e.target.value === "US" ? "US" : "CN");
            setSelectedAdvanceDate(null);
          }}
          aria-label="下单市场"
        >
          <option value="CN">A股 (CN T+1)</option>
          <option value="US">美股 (US T+0)</option>
        </select>
        </label>
        <label className="field"><span>方向</span>
        <select
          className="select"
          value={side}
          onChange={(e) => setSide(e.target.value === "SELL" ? "SELL" : "BUY")}
          aria-label="买卖方向"
        >
          <option value="BUY">买入 (BUY)</option>
          <option value="SELL">卖出 (SELL)</option>
        </select>
        </label>
        <label className="field"><span>委托类型</span>
        <select
          className="select"
          value={orderType}
          onChange={(e) => setOrderType(e.target.value === "limit" ? "limit" : "market")}
          aria-label="订单类型"
        >
          <option value="market">市价单</option>
          <option value="limit">限价单</option>
        </select>
        </label>
        <label className="field"><span>股数</span>
        <input
          className="input"
          type="number"
          min={1}
          step={1}
          value={quantity}
          onChange={(e) => setQuantity(Number(e.target.value) || 0)}
          aria-label="下单数量"
        />
        </label>
        {orderType === "limit" && (
          <label className="field"><span>限价</span>
        <input
            className="input"
            type="number"
            step="0.01"
            value={limitPrice}
            onChange={(e) => setLimitPrice(e.target.value)}
            placeholder="限价"
            aria-label="限价价格"
          />
        </label>
        )}
        <details className="disclosure wide">
          <summary>市价单与限价单说明</summary>
          <p><strong>市价单</strong>　选择买卖方向并填写股数即可提交。系统以当前模拟交易日的开盘价为基准，买入加滑点，卖出减滑点。算出的成交价超出当日最低价与最高价的范围时，订单会被拒绝。</p>
          <p><strong>限价单</strong>　选择买卖方向，填写股数和限价。买入限价是你愿意支付的最高价，卖出限价是你愿意接受的最低价。系统在提交时按当日开盘价判断，开盘价不满足限价条件时会立即拒单。</p>
        </details>
        <button type="submit" className="btn wide" disabled={submitting || beyondMarketToday}>
          提交模拟订单
        </button>

      </form>
      {beyondMarketToday && <p className="err" role="status">账户日期晚于所选市场的实际日期，暂时无法下单。</p>}
      {renderFeedback("order")}
      <div className="setup-create flow">
        <h3>交易日管理</h3>
        <TradingDatePicker key={`${market}-${currentDate}-${[...new Set(holdingMarkets)].sort().join()}`}
          label="目标交易日" purpose="advance" market={market} value={advanceDate}
          minDate={nextTradeDate ?? undefined} maxDate={advanceMaxDate}
          disabled={submitting || !nextTradeDate} onChange={setSelectedAdvanceDate} />
        <p className="muted">{nextTradeDate
          ? `可推进范围为 ${nextTradeDate} 至 ${advanceMaxDate ?? "市场当地今天"}，提交时校验当天行情。`
          : "截至实际日期，账户当前日期之后暂无可推进的交易日。"}</p>
        <button type="button" className="btn btn-secondary" disabled={submitting || !canAdvance}
          onClick={() => void handleAdvanceDay()}>推进下一交易日</button>
        {renderFeedback("advance")}
      </div>
      <details className="disclosure">
        <summary>交易规则与费用</summary>
        <p>模拟 A 股实行 T+1、100 股整手买入和 ±10% 涨跌幅限制。</p>
        {savedFees && (
          <form className="flow" onSubmit={handleSaveFees}>
            {feeFields.map(({ key, label, scale, max }) => (
              <label className="field" key={key}>
                <span>{label}</span>
                <input className="input" type="number" min={0} max={max} step="any" required
                  value={feeEdits[key] ?? Number((savedFees[key] * scale).toPrecision(14))}
                  disabled={submitting}
                  onChange={(event) => setFeeEdits({ ...feeEdits, [key]: event.target.value })} />
              </label>
            ))}
            <button type="submit" className="btn btn-secondary" disabled={submitting || !Object.keys(feeEdits).length}>保存费用设置</button>
            {renderFeedback("fees")}
          </form>
        )}
      </details>
      <div className="setup-create flow">
        <h3>账户管理</h3>
        <button type="button" className="btn btn-danger" disabled={submitting}
          onClick={() => {
            setResetDate("");
            setResetCapital(String(account?.initial_capital ?? defaultInitialCapital));
            setResetOpen(true);
            resetDialog.current?.showModal();
          }}>重置账户</button>
        {renderFeedback("reset")}
      </div>
      <dialog ref={resetDialog} className="confirm-dialog" aria-labelledby="reset-title" aria-describedby="reset-description"
        onClose={() => setResetOpen(false)}>
        <div className="flow">
          <h2 id="reset-title">重置模拟账户？</h2>
          <p id="reset-description">重置会永久清空持仓、委托、成交和净值历史。</p>
          <label className="field">
            <span>初始资金（元）</span>
            <input className="input" type="number" min={0.01} max={maxInitialCapital} step={0.01}
              value={resetCapital} onChange={(event) => setResetCapital(event.target.value)} required />
          </label>
          {resetOpen && <TradingDatePicker label="起始交易日" purpose="reset" market={market} value={resetDate}
            anchorDate={currentDate} maxDate={marketToday} onChange={setResetDate} />}
          <div className="dialog-actions">
            <button className="btn btn-secondary" type="button" autoFocus onClick={() => resetDialog.current?.close()}>取消</button>
            <button className="btn btn-danger" type="button" disabled={!validInitialCapital || Boolean(marketToday && resetDate > marketToday)} onClick={() => {
              resetDialog.current?.close();
              void handleReset();
            }}>确认重置</button>
          </div>
        </div>
      </dialog>

        </aside>
        <div className="results-column flow ledger-results">
        <div className="card">
          <div className="panel-heading">
            <h2 id="paper-equity" ref={portfolioHeading} tabIndex={-1}>账户权益与累计盈亏</h2>
            <small>盈亏柱：红正、绿负</small>
          </div>
          <div className="chart-frame"><div ref={pnlElRef} data-testid="paper-pnl-chart" className="chart-box-sm" role="img" aria-label="账户权益与累计盈亏图" />
          {!account && <div className="chart-empty">{initialLoading ? "正在加载账户" : "暂无账户数据"}</div>}</div>
        </div>
        <div className="card">
          <h3 id="paper-holdings" className="card-title">持仓明细</h3>
          <div data-testid="paper-holdings" className="table-wrap" tabIndex={0} role="region" aria-label="模拟持仓表">
            {initialLoading ? (
              <div style={{ padding: 14 }}>加载持仓中...</div>
            ) : positions.length === 0 ? (
              <div className="muted" style={{ padding: 14 }}>
                当前暂无持仓（可使用交易面板提交模拟订单）
              </div>
            ) : (
              <table className="data-table numeric-after-two">
                <thead>
                  <tr>
                    <th>代码</th>
                    <th>市场</th>
                    <th>持仓</th>
                    <th>可卖(T+1)</th>
                    <th>成本价</th>
                    <th>现价</th>
                    <th>市值</th>
                    <th>浮动盈亏</th>
                  </tr>
                </thead>
                <tbody>
                  {positions.map((pos) => (
                    <tr key={`${pos.market}-${pos.symbol}`}>
                      <td>{pos.symbol}</td>
                      <td>{pos.market}</td>
                      <td>{pos.quantity}</td>
                      <td>{pos.sellable_qty}</td>
                      <td>{formatNumber(pos.avg_cost)}</td>
                      <td>{formatNumber(pos.mark_price ?? pos.market_price)}</td>
                      <td>{formatNumber(pos.market_value)}</td>
                      <td className={pos.unrealized_pnl >= 0 ? "pos-num" : "neg-num"}>
                        {formatNumber(pos.unrealized_pnl)}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </div>
        </div>

      <div className="grid-2 ledger-tables">
        <div className="card">
          <h3 id="paper-orders" className="card-title">委托记录 ({(account?.orders || []).length})</h3>
          <div className="table-wrap" style={{ maxHeight: 200 }} tabIndex={0} role="region" aria-label="委托记录表">
            <table className="data-table orders-table">
              <thead>
                <tr>
                  <th>日期</th>
                  <th>代码</th>
                  <th>方向</th>
                  <th>数量</th>
                  <th>状态</th>
                  <th>说明</th>
                </tr>
              </thead>
              <tbody>
                {(account?.orders || []).length === 0 ? (
                  <tr>
                    <td colSpan={6} className="muted">
                      暂无委托记录
                    </td>
                  </tr>
                ) : (
                  (account?.orders || []).slice(0, 15).map((ord, idx) => (
                    <tr key={ord.order_id || idx}>
                      <td>{ord.trade_date || "—"}</td>
                      <td>{ord.symbol}</td>
                      <td>{ord.side}</td>
                      <td>{ord.requested_qty ?? ord.quantity}</td>
                      <td>{ord.status === "FILLED" ? "已成交" : ord.status === "REJECTED" ? "已拒绝" : ord.status}</td>
                      <td>
                        {ord.reject_reason ||
                          ord.reason ||
                          (ord.status === "REJECTED" ? ord.reject_code || "已拒绝" : "已成交")}
                      </td>
                    </tr>
                  ))
                )}
              </tbody>
            </table>
          </div>
        </div>

        <div className="card">
          <h3 id="paper-fills" className="card-title">成交明细 ({(account?.fills || []).length})</h3>
          <div className="table-wrap" style={{ maxHeight: 200 }} tabIndex={0} role="region" aria-label="成交明细表">
            <table className="data-table fills-table">
              <thead>
                <tr>
                  <th>日期</th>
                  <th>代码</th>
                  <th>方向</th>
                  <th>数量</th>
                  <th>成交价</th>
                  <th>总费用</th>
                </tr>
              </thead>
              <tbody>
                {(account?.fills || []).length === 0 ? (
                  <tr>
                    <td colSpan={6} className="muted">
                      暂无成交记录
                    </td>
                  </tr>
                ) : (
                  (account?.fills || []).slice(0, 15).map((f, idx) => {
                    const fees =
                      (f.commission ?? 0) + (f.transfer_fee ?? 0) + (f.stamp_duty ?? 0);
                    return (
                      <tr key={f.fill_id || idx}>
                        <td>{f.trade_date || "—"}</td>
                        <td>{f.symbol}</td>
                        <td>{f.side}</td>
                        <td>{f.quantity}</td>
                        <td>{formatNumber(f.fill_price)}</td>
                        <td>{formatNumber(fees)}</td>
                      </tr>
                    );
                  })
                )}
              </tbody>
            </table>
          </div>
        </div>
      </div>
        </div>
      </div>
    </div>
  );
}
