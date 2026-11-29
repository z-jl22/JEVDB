"""FastAPI REST & SSE backend integrating M1 storage/ingest, M2 quant/ledger, and M3 Pi agent."""

from __future__ import annotations

import asyncio
import json
import math
import os
import threading
from calendar import monthrange
from collections.abc import Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any, Literal

import anyio
import duckdb
import exchange_calendars
import jevdb
from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, BeforeValidator, Field, SecretStr, field_validator, model_validator

from stock_research.agent.pi_runner import run_research_query
from stock_research.config import get_settings
from stock_research.api.workbench_settings import normalize_model_url, router as workbench_settings_router
from stock_research.quant.backtest import (
    ModelNewsUnavailableError,
    _resolve_int_param,
    _to_date as _backtest_to_date,
    classify_news_sentiment,
    compare_strategies,
    load_bars_from_duckdb,
    run_backtest,
)
from stock_research.quant.ledger import PaperAccountService, paper_today
from stock_research.quant.risk import _extract_price_series, compute_portfolio_risk
from stock_research.quant.strategies import (
    SENTIMENT_MOMENTUM_STRATEGY_ID,
    StrategyNotFoundError,
    StrategySpec,
    ensure_builtin_strategies,
    get_strategy,
    list_strategies,
    save_strategy,
)
from stock_research.storage.ingest.akshare_cn import (
    SectorMatchError,
    ingest_a_share_sector,
    ingest_a_share_stock,
    lookup_cn_stock_name,
    match_sector_name,
    normalize_cn_symbol,
)
from stock_research.storage.ingest.finnhub_us import (
    ingest_finnhub_earnings,
    ingest_finnhub_news,
)
from stock_research.storage.ingest.sec_edgar import ingest_sec_edgar
from stock_research.storage.ingest.yfinance_us import ingest_us_stock, lookup_us_stock_name
from stock_research.storage.news_sentiment import BacktestNewsPreparation, analyze_backtest_news, analyze_stock_news
from stock_research.storage.schema import NEWS_SENTIMENT_JOIN, db_session, ensure_baseline_seeded

_MARKET_DB_LOCK = threading.RLock()
_WEB_DIST_DIR = Path(__file__).resolve().parents[1] / "web" / "dist"


def _resolve_market_db_path() -> str:
    env_db = os.environ.get("JEVDB_MARKET_DB")
    if env_db:
        return env_db
    return str(get_settings().db_path)


def _ensure_baseline_seeded(con: duckdb.DuckDBPyConnection) -> None:
    ensure_baseline_seeded(con, seed_strategies=True)


def _prepare_backtest_news(
    db_path: str,
    market: str,
    strategy_ids: list[str],
    symbols: list[str],
    start_date: str,
    end_date: str,
    *,
    enabled: bool,
) -> BacktestNewsPreparation | None:
    if not enabled or market != "CN" or SENTIMENT_MOMENTUM_STRATEGY_ID not in strategy_ids:
        return None
    if not get_settings(ensure_dirs=False).deepseek_api_key:
        return None
    start, end = _backtest_to_date(start_date), _backtest_to_date(end_date)
    if start > end:
        raise ValueError(f"start_date ({start}) must not exceed end_date ({end})")
    with _MARKET_DB_LOCK, db_session(db_path) as con:
        _ensure_baseline_seeded(con)
        specs = {sid: get_strategy(sid, con=con) for sid in dict.fromkeys(strategy_ids)}
    lookback_days = _resolve_int_param(specs[SENTIMENT_MOMENTUM_STRATEGY_ID].params, "sentiment_lookback_days", 3, 1)
    normalized = sorted({_normalize_symbol_for_market(symbol, market) for symbol in symbols})
    return analyze_backtest_news(db_path, normalized, start, end, lookback_days)


def _backtest_news_issue(detail: str, analysis: dict[str, str | int] | None) -> str:
    if analysis is None:
        return detail
    if analysis["status"] == "unavailable":
        if analysis.get("reason") in {"timeout", "connection_timeout"}:
            return "回测所需的新闻情绪分析请求超时。请检查模型连接或超时设置后重试。"
        return "回测所需的新闻情绪分析失败。请检查模型服务后重试。"
    if not analysis["total"] and not analysis.get("fetched"):
        if analysis.get("fetch_errors"):
            return "历史新闻搜索暂不可用，无法为所选股票和回测区间补齐新闻。请稍后重试。"
        if "fetched" in analysis:
            return "已按所选股票和回测日期搜索，未找到带有可核实发布时间的历史新闻。"
    return detail


def _backtest_news_error(detail: str, news: BacktestNewsPreparation | None) -> JSONResponse:
    if news is None:
        return JSONResponse({"detail": detail}, status_code=422)
    return JSONResponse(_json_safe({
        "detail": _backtest_news_issue(detail, news.analysis),
        "news_items": news.items,
    }), status_code=422)


def _reject_bool_num(v: Any) -> Any:
    if isinstance(v, bool):
        raise ValueError("must be a finite number, not a boolean")
    return v


def _normalize_market_symbol(sym: str, mkt: str | None) -> tuple[str, str]:
    clean_sym = sym.strip().upper()
    if mkt in (None, "CN"):
        try:
            code6, _, _ = normalize_cn_symbol(clean_sym)
            return code6, "CN"
        except ValueError:
            pass
    return clean_sym, mkt or ("CN" if clean_sym.isdigit() else "US")


def _normalize_symbol_for_market(sym: str, mkt: str | None) -> str:
    clean = str(sym or "").strip().upper()
    if not clean:
        return ""
    mkt_u = str(mkt or "").strip().upper() or None
    norm_sym, _ = _normalize_market_symbol(clean, mkt_u)
    return norm_sym


def _json_safe(obj: Any) -> Any:
    if obj is None or isinstance(obj, (bool, str, int)):
        return obj
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, Decimal):
        val = float(obj)
        return val if math.isfinite(val) else None
    if isinstance(obj, (date, datetime)):
        return obj.isoformat()
    if isinstance(obj, Path):
        return str(obj)
    if isinstance(obj, dict):
        return {str(k): _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [_json_safe(v) for v in obj]
    return str(obj)


def _rows_to_dicts(cursor_desc: Any, rows: list[tuple[Any, ...]]) -> list[dict[str, Any]]:
    cols = [col[0] for col in (cursor_desc or [])]
    return [_json_safe(dict(zip(cols, row))) for row in rows]


def _lookup_paper_bar(
    con: duckdb.DuckDBPyConnection,
    symbol: str,
    market: str,
    trade_date: str,
) -> dict[str, float] | None:
    bars = load_bars_from_duckdb(
        [symbol], end_date=trade_date, market=market, con=con, include_baseline=False,
    )
    if not bars or bars[-1]["date"] != trade_date:
        return None
    latest = bars[-1]
    bar = {key: latest[key] for key in ("open", "high", "low", "close")}
    if len(bars) > 1:
        bar["prev_close"] = bars[-2]["close"]
    return bar


@lru_cache(maxsize=4)
def _backtest_calendar(market: str, year: int) -> tuple[Any, date, date]:
    name = {"CN": "XSHG", "US": "XNYS"}[market]
    default = exchange_calendars.get_calendar(name)
    lower, upper = default.bound_min(), default.bound_max()
    start = lower.date() if lower is not None else date(1900, 1, 1)
    end = min(upper.date(), date(year, 12, 31)) if upper is not None else date(year, 12, 31)
    return exchange_calendars.get_calendar(name, start=start.isoformat(), end=end.isoformat()), start, end


def _check_paper_session(market: str, trade_date: str) -> None:
    today = paper_today(market)
    if trade_date > today:
        raise ValueError(f"{market} 交易日期 {trade_date} 不能晚于实际日期 {today}。")
    day = date.fromisoformat(trade_date)
    calendar, start, end = _backtest_calendar(market, int(today[:4]))
    if not start <= day <= end or not calendar.is_session(trade_date):
        raise ValueError(f"{trade_date} 不是 {market} 市场可确认的交易日。")


def _paper_sessions(markets: set[str], start: date, end: date) -> Iterator[str]:
    common_sessions = None
    for market in sorted(markets):
        today = date.fromisoformat(paper_today(market))
        calendar, lower, upper = _backtest_calendar(market, today.year)
        first, last = max(start, lower), min(end, upper, today)
        if first > last:
            return
        sessions = calendar.sessions[calendar.sessions.slice_indexer(first.isoformat(), last.isoformat())]
        common_sessions = sessions if common_sessions is None else common_sessions.intersection(sessions)
        if common_sessions.empty:
            return
    if common_sessions is not None:
        yield from (session.date().isoformat() for session in common_sessions)


def _next_paper_session(markets: set[str], start: date, *, after: bool = False) -> str | None:
    if after and start == date.max:
        return None
    first = start + timedelta(days=1) if after else start
    return next(_paper_sessions(markets, first, date.max), None)


def _resolve_paper_session(markets: set[str], requested_date: str) -> str:
    for market in sorted(markets):
        today = paper_today(market)
        if requested_date > today:
            raise ValueError(f"{market} 交易日期 {requested_date} 不能晚于实际日期 {today}。")
    session = _next_paper_session(markets, date.fromisoformat(requested_date))
    if session is None:
        raise ValueError(f"从 {requested_date} 起，截至实际日期没有可确认的交易日。")
    return session


def _paper_data_dates(
    con: duckdb.DuckDBPyConnection, market: str, through: str, *, start: str = "0001-01-01",
) -> list[str]:
    rows = con.execute(
        """SELECT DISTINCT trade_date FROM market_bars
           WHERE market = ? AND trade_date BETWEEN CAST(? AS DATE) AND CAST(? AS DATE)
             AND TRIM(source) <> '' AND source <> 'static_baseline'
             AND open > 0 AND high > 0 AND low > 0 AND close > 0
             AND isfinite(open) AND isfinite(high) AND isfinite(low) AND isfinite(close)
           ORDER BY trade_date DESC""",
        [market, start, through],
    ).fetchall()
    return [row[0].isoformat() for row in rows]


def _latest_paper_date(con: duckdb.DuckDBPyConnection, market: str) -> str | None:
    for trade_date in _paper_data_dates(con, market, paper_today(market)):
        try:
            _check_paper_session(market, trade_date)
        except ValueError:
            continue
        return trade_date
    return None


def _expected_backtest_sessions(market: str, start: date, end: date) -> tuple[set[str], bool]:
    now = datetime.now(timezone.utc)
    calendar, calendar_start, calendar_end = _backtest_calendar(market, now.year)
    end = min(end, now.astimezone(calendar.tz).date())
    if start > end:
        return set(), False
    known_start, known_end = max(start, calendar_start), min(end, calendar_end)
    sessions = set()
    if known_start <= known_end:
        known = calendar.sessions[calendar.sessions.slice_indexer(known_start.isoformat(), known_end.isoformat())]
        sessions = set(known.strftime("%Y-%m-%d"))
        if len(known) and known[-1].date() == end and calendar.session_close(known[-1]) > now:
            sessions.remove(end.isoformat())
    estimated = start < calendar_start or end > calendar_end
    if estimated:
        unknown_ranges = ((start.toordinal(), min(end.toordinal() + 1, calendar_start.toordinal())),
                          (max(start.toordinal(), calendar_end.toordinal() + 1), end.toordinal() + 1))
        for first, stop in unknown_ranges:
            sessions.update(day.isoformat() for ordinal in range(first, stop)
                            if (day := date.fromordinal(ordinal)).weekday() < 5)
    return sessions, estimated


@dataclass
class _BacktestBarCoverage:
    symbols: list[str]
    fetched_symbols: list[str]
    skipped_symbols: list[str]
    missing_sessions: dict[str, int]
    estimated: bool

    def response_fields(self) -> dict[str, Any]:
        fields: dict[str, Any] = {}
        if self.fetched_symbols:
            fields["auto_fetched_symbols"] = self.fetched_symbols
        if self.skipped_symbols:
            fields["skipped_symbols"] = self.skipped_symbols
        if self.missing_sessions:
            fields["missing_bar_sessions"] = self.missing_sessions
        if self.estimated:
            fields["estimated_bar_calendar"] = True
        return fields


def _prepare_backtest_bars(
    symbols: list[str],
    market: str,
    start_date: str,
    end_date: str,
    db_path: str,
    *,
    auto_fetch: bool,
) -> _BacktestBarCoverage:
    """Check usable daily bars, optionally fetch gaps, and describe the resulting coverage."""
    start_dt = _backtest_to_date(start_date)
    end_dt = _backtest_to_date(end_date)
    if start_dt > end_dt:
        raise ValueError(f"start_date ({start_dt}) must not exceed end_date ({end_dt})")
    if market not in {"CN", "US"}:
        raise ValueError(f"market must be 'CN' or 'US', got {market!r}")
    symbols = list(dict.fromkeys(_normalize_symbol_for_market(symbol, market) for symbol in symbols))
    range_args = {"start_date": start_dt.isoformat(), "end_date": end_dt.isoformat()}
    expected, estimated = _expected_backtest_sessions(market, start_dt, end_dt)

    def stored_dates(con: duckdb.DuckDBPyConnection) -> dict[str, set[str]]:
        coverage: dict[str, set[str]] = {symbol: set() for symbol in symbols}
        for bar in load_bars_from_duckdb(symbols, market=market, con=con, **range_args):
            coverage[bar["symbol"]].add(bar["date"])
        return coverage

    with db_session(db_path) as con:
        _ensure_baseline_seeded(con)
        before = stored_dates(con)
    to_fetch = [symbol for symbol in symbols if expected - before[symbol]] if auto_fetch else []
    ingest = ingest_a_share_stock if market == "CN" else ingest_us_stock
    for symbol in to_fetch:
        try:
            ingest(symbol=symbol, db_path=db_path, include_fundamentals=False, include_news=False, **range_args)
        except Exception:
            continue
    after = before
    if to_fetch:
        with db_session(db_path) as con:
            after = stored_dates(con)
    usable = [symbol for symbol in symbols if after[symbol]]
    skipped = [symbol for symbol in symbols if not after[symbol]]
    if not usable:
        raise ValueError(f"{', '.join(symbols)} 在所选区间没有可用日线，无法回测。")
    return _BacktestBarCoverage(
        symbols=usable,
        fetched_symbols=[symbol for symbol in to_fetch if after[symbol] - before[symbol]],
        skipped_symbols=skipped,
        missing_sessions={symbol: len(missing) for symbol in usable if (missing := expected - after[symbol])},
        estimated=estimated,
    )


# ---------------------------------------------------------------------------
# Pydantic Request Schemas
# ---------------------------------------------------------------------------


class ModelConnectionRequest(BaseModel):
    base_url: str | None = None
    api_key: SecretStr | None = None
    model: str | None = None

    @field_validator("base_url")
    @classmethod
    def _validate_base_url(cls, value: str | None) -> str | None:
        return normalize_model_url(value or "")

    @field_validator("model")
    @classmethod
    def _validate_model(cls, value: str | None) -> str | None:
        model = (value or "").strip()
        if model and not model.isprintable():
            raise ValueError("Model ID 不能包含控制字符。")
        return model or None

    def connection_overrides(self) -> dict[str, str]:
        key = self.api_key.get_secret_value().strip() if self.api_key else ""
        options = {"base_url": self.base_url, "api_key": key, "model": self.model}
        return {name: value for name, value in options.items() if value}


class AgentQueryRequest(ModelConnectionRequest):
    prompt: str
    mode: str = "auto"
    session_id: str | None = None

    @field_validator("prompt")
    @classmethod
    def _validate_prompt(cls, value: str) -> str:
        clean = str(value or "").strip()
        if not clean:
            raise ValueError("Research prompt must be non-empty")
        return clean


_StrictInt = Annotated[int, BeforeValidator(_reject_bool_num)]
_StrictFloat = Annotated[float, BeforeValidator(_reject_bool_num)]


def _validate_market_date_range(start: date | None, end: date | None) -> None:
    if (start is None) != (end is None):
        raise ValueError("请同时选择日线开始日期和结束日期。")
    if start is not None and end is not None and start > end:
        raise ValueError("日线开始日期不能晚于结束日期。")


class MarketIngestRequest(BaseModel):
    kind: Literal[
        "a_share_sector",
        "a_share_stock",
        "us_stock",
        "sec_edgar",
        "finnhub_news",
        "finnhub_earnings",
    ]
    symbol: str | None = None
    sector: str | None = None
    days: _StrictInt = Field(default=30, ge=1, le=3650)
    period: str = "6mo"
    start_date: date | None = None
    end_date: date | None = None
    from_date: str | None = None
    to_date: str | None = None
    category: str = "general"
    force: bool = False
    top_constituents: _StrictInt = Field(default=5, ge=1, le=30)
    analyze_news: bool = False
    news_connection: ModelConnectionRequest | None = None

    @model_validator(mode="after")
    def _validate_kind_fields(self) -> "MarketIngestRequest":
        if self.kind in ("a_share_stock", "us_stock"):
            _validate_market_date_range(self.start_date, self.end_date)
        if self.kind in ("a_share_stock", "us_stock", "sec_edgar"):
            if not (self.symbol and self.symbol.strip()):
                raise ValueError(f"'symbol' is required for kind={self.kind!r}")
            self.symbol = self.symbol.strip().upper()
        elif self.kind == "a_share_sector":
            if self.sector is not None and not self.sector.strip():
                raise ValueError("'sector' must be non-empty when provided")
            self.sector = (self.sector or "电力").strip()
        elif self.kind == "finnhub_news":
            if self.symbol is not None:
                self.symbol = self.symbol.strip().upper() or None
        elif self.kind == "finnhub_earnings":
            if self.symbol is not None:
                self.symbol = self.symbol.strip().upper() or None
        return self


class QuantBacktestRequest(BaseModel):
    strategy_id: str = Field(..., min_length=1)
    symbols: list[str] = Field(..., min_length=1)
    start_date: str = Field(..., min_length=4)
    end_date: str = Field(..., min_length=4)
    initial_capital: _StrictFloat = Field(default=100000.0, gt=0.0, le=1e12)
    seed: _StrictInt = 42
    market: str = "CN"
    auto_fetch: bool = False
    analyze_news: bool = False

    @field_validator("start_date", "end_date")
    @classmethod
    def _validate_iso_date(cls, v: str) -> str:
        _backtest_to_date(v)
        return v

    @field_validator("initial_capital")
    @classmethod
    def _validate_finite_cap(cls, v: float) -> float:
        if not math.isfinite(v):
            raise ValueError("initial_capital must be a finite number")
        return v

    @field_validator("strategy_id")
    @classmethod
    def _strip_strategy_id(cls, v: str) -> str:
        clean = v.strip()
        if not clean:
            raise ValueError("strategy_id must be non-empty")
        return clean

    @field_validator("symbols")
    @classmethod
    def _clean_symbols(cls, v: list[str]) -> list[str]:
        cleaned = [str(s).strip().upper() for s in v if str(s).strip()]
        if not cleaned:
            raise ValueError("symbols must contain at least one symbol")
        return cleaned

    @model_validator(mode="after")
    def _normalize_symbols_for_market(self) -> "QuantBacktestRequest":
        mkt_u = str(self.market or "CN").strip().upper() or "CN"
        self.symbols = list(
            dict.fromkeys(_normalize_symbol_for_market(s, mkt_u) for s in self.symbols)
        )
        return self


class QuantCompareRequest(BaseModel):
    strategy_ids: list[str] = Field(..., min_length=1)
    symbols: list[str] = Field(..., min_length=1)
    start_date: str = Field(..., min_length=4)
    end_date: str = Field(..., min_length=4)
    initial_capital: _StrictFloat = Field(default=100000.0, gt=0.0, le=1e12)
    market: str = "CN"
    seed: _StrictInt = 42
    sort_by: str = "sharpe_ratio"
    auto_fetch: bool = False
    analyze_news: bool = False

    @field_validator("start_date", "end_date")
    @classmethod
    def _validate_iso_date(cls, v: str) -> str:
        _backtest_to_date(v)
        return v

    @field_validator("initial_capital")
    @classmethod
    def _validate_finite_cap(cls, v: float) -> float:
        if not math.isfinite(v):
            raise ValueError("initial_capital must be a finite number")
        return v

    @field_validator("strategy_ids")
    @classmethod
    def _clean_strategy_ids(cls, v: list[str]) -> list[str]:
        cleaned = [str(s).strip() for s in v if str(s).strip()]
        if not cleaned:
            raise ValueError("strategy_ids must contain at least one strategy_id")
        return cleaned

    @field_validator("symbols")
    @classmethod
    def _clean_symbols(cls, v: list[str]) -> list[str]:
        cleaned = [str(s).strip().upper() for s in v if str(s).strip()]
        if not cleaned:
            raise ValueError("symbols must contain at least one symbol")
        return cleaned

    @model_validator(mode="after")
    def _normalize_symbols_for_market(self) -> "QuantCompareRequest":
        mkt_u = str(self.market or "CN").strip().upper() or "CN"
        self.symbols = list(
            dict.fromkeys(_normalize_symbol_for_market(s, mkt_u) for s in self.symbols)
        )
        return self


class PortfolioRiskRequest(BaseModel):
    holdings: list[dict[str, Any]] = Field(default_factory=list)
    price_history: dict[str, Any] | None = None
    benchmark_history: list[Any] | None = None
    days: _StrictInt = Field(default=120, ge=2, le=3650)
    start_date: str | None = None
    end_date: str | None = None
    confidence: _StrictFloat = Field(default=0.95, gt=0.5, lt=1.0)

    @field_validator("start_date", "end_date")
    @classmethod
    def _validate_optional_iso_date(cls, v: str | None) -> str | None:
        if v is None:
            return None
        clean = str(v).strip()
        if not clean:
            return None
        _backtest_to_date(clean)
        return clean

    @model_validator(mode="after")
    def _validate_date_order(self) -> "PortfolioRiskRequest":
        if self.start_date and self.end_date:
            if _backtest_to_date(self.start_date) > _backtest_to_date(self.end_date):
                raise ValueError(
                    f"start_date ({self.start_date}) must not exceed end_date ({self.end_date})"
                )
        return self

    @field_validator("confidence")
    @classmethod
    def _validate_finite_conf(cls, v: float) -> float:
        if not math.isfinite(v):
            raise ValueError("confidence must be a finite number")
        return v

    @field_validator("price_history")
    @classmethod
    def _validate_price_history(cls, v: dict[str, Any] | None) -> dict[str, Any] | None:
        if v is None:
            return None
        for sym, entries in v.items():
            try:
                _extract_price_series(entries)
            except (ValueError, TypeError) as exc:
                raise ValueError(f"price_history[{sym!r}]: {exc}") from exc
        return v

    @field_validator("benchmark_history")
    @classmethod
    def _validate_benchmark_history(cls, v: list[Any] | None) -> list[Any] | None:
        if v is None:
            return None
        try:
            _extract_price_series(v)
        except (ValueError, TypeError) as exc:
            raise ValueError(f"benchmark_history: {exc}") from exc
        return v

    @field_validator("holdings")
    @classmethod
    def _validate_holdings(cls, holdings: list[dict[str, Any]]) -> list[dict[str, Any]]:
        for idx, h in enumerate(holdings):
            if not isinstance(h, dict):
                raise ValueError(f"holdings[{idx}] must be an object")
            for key in ("weight", "quantity", "market_value", "value"):
                if key not in h or h[key] is None:
                    continue
                val = h[key]
                if isinstance(val, str) and not val.strip():
                    continue
                if isinstance(val, bool):
                    raise ValueError(f"holdings[{idx}].{key} must be a finite number")
                try:
                    num = float(val)
                except (TypeError, ValueError) as exc:
                    raise ValueError(f"holdings[{idx}].{key} must be a finite number") from exc
                if not math.isfinite(num):
                    raise ValueError(f"holdings[{idx}].{key} must be a finite number")
        return holdings


class PaperOrderRequest(BaseModel):
    symbol: str = Field(..., min_length=1)
    side: str = Field(..., min_length=1)
    quantity: _StrictInt = Field(..., gt=0, le=2_000_000_000)
    order_type: str = "market"
    limit_price: _StrictFloat | None = None
    market: str = "CN"
    trade_date: str | None = None
    # Accept legacy payloads while pricing Web orders from the market database.
    reference_bar: dict[str, Any] | None = None
    strategy_id: str | None = None
    price_limit_rate: _StrictFloat | None = None

    @field_validator("symbol", "side")
    @classmethod
    def _clean_upper(cls, v: str) -> str:
        clean = v.strip().upper()
        if not clean:
            raise ValueError("field must be non-empty")
        return clean

    @field_validator("limit_price", "price_limit_rate")
    @classmethod
    def _validate_finite_opt_float(cls, v: float | None) -> float | None:
        if v is not None and not math.isfinite(v):
            raise ValueError("must be a finite number")
        return v


class PaperAdvanceDayRequest(BaseModel):
    new_date: str = Field(..., min_length=8)
    market: Literal["CN", "US"] = "CN"
    # Accept legacy payloads while pricing Web valuations from the market database.
    mark_prices: dict[str, float] | None = None

    @field_validator("mark_prices", mode="before")
    @classmethod
    def _reject_bool_mark_prices(cls, v: Any) -> Any:
        if v is None:
            return None
        if not isinstance(v, dict):
            raise ValueError("mark_prices must be a JSON object")
        for sym, px in v.items():
            if isinstance(px, bool):
                raise ValueError(f"mark_prices[{sym!r}] must be a finite number, not a boolean")
        return v

    @field_validator("mark_prices")
    @classmethod
    def _validate_mark_prices(cls, v: dict[str, float] | None) -> dict[str, float] | None:
        if v is not None:
            for sym, px in v.items():
                if not math.isfinite(px):
                    raise ValueError(f"mark_prices[{sym!r}] must be a finite number")
        return v


class PaperResetRequest(BaseModel):
    initial_capital: _StrictFloat = Field(default=100000.0, gt=0.0, le=1e12)
    initial_date: str | None = None
    market: Literal["CN", "US"] = "CN"

    @field_validator("initial_capital")
    @classmethod
    def _validate_finite_cap(cls, v: float) -> float:
        if not math.isfinite(v):
            raise ValueError("initial_capital must be a finite number")
        return v


# ---------------------------------------------------------------------------
# FastAPI App Factory
# ---------------------------------------------------------------------------


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    def _init_on_startup() -> None:
        with _MARKET_DB_LOCK:
            with db_session(_resolve_market_db_path()) as con:
                _ensure_baseline_seeded(con)
                initial_date = _latest_paper_date(con, "CN") or _latest_paper_date(con, "US")
        # Ensure paper-ledger schema exists without retaining open handles.
        PaperAccountService(initial_date=initial_date)

    await anyio.to_thread.run_sync(_init_on_startup)
    yield


def create_app() -> FastAPI:
    application = FastAPI(
        title="JEVDB Stock Research & Paper-Trading API",
        version="0.1.0",
        lifespan=_lifespan,
    )

    application.include_router(workbench_settings_router)

    @application.exception_handler(RequestValidationError)
    async def validation_exception_handler(
        _request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        errors = exc.errors()
        if (_request.url.path.startswith("/api/agent/")
                or _request.url.path in {"/api/market/ingest", "/api/workbench/settings"}):
            for error in errors:
                error.pop("input", None)
        return JSONResponse(
            status_code=422,
            content={"detail": _json_safe(errors)},
        )

    # ---- Health & Misc ----

    @application.get("/api/health")
    def api_health() -> dict[str, str]:
        return {
            "status": "ok",
            "jevdb_version": str(getattr(jevdb, "__version__", "0.1.0")),
            "duckdb_version": str(duckdb.__version__),
        }

    @application.get("/favicon.ico")
    def favicon() -> Response:
        return Response(status_code=204)

    # ---- Agent Research Endpoints ----

    @application.get("/api/agent/settings")
    def api_agent_settings() -> dict[str, str | bool]:
        settings = get_settings(ensure_dirs=False)
        return {
            "base_url": settings.deepseek_base_url,
            "has_api_key": bool(settings.deepseek_api_key),
            "model": settings.deepseek_model,
        }

    @application.post("/api/agent/query")
    async def api_agent_query(req: AgentQueryRequest) -> JSONResponse:
        def _run() -> dict[str, Any]:
            return run_research_query(
                prompt=req.prompt,
                mode=req.mode,
                session_id=req.session_id,
                **req.connection_overrides(),
            )

        try:
            result = await anyio.to_thread.run_sync(_run)
            return JSONResponse(_json_safe(result))
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except TimeoutError as exc:
            raise HTTPException(status_code=504, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    @application.get("/api/agent/stream")
    async def api_agent_stream(
        prompt: str = Query(...),
        mode: str = Query("auto"),
        session_id: str | None = Query(None),
    ) -> StreamingResponse:
        clean_prompt = str(prompt or "").strip()
        if not clean_prompt:
            raise HTTPException(status_code=422, detail="Research prompt must be non-empty")
        return await api_agent_stream_post(AgentQueryRequest(prompt=clean_prompt, mode=mode, session_id=session_id))

    @application.post("/api/agent/stream")
    async def api_agent_stream_post(req: AgentQueryRequest) -> StreamingResponse:
        queue: asyncio.Queue[tuple[str, dict[str, Any]] | None] = asyncio.Queue()
        loop = asyncio.get_running_loop()

        def _on_event(ev: dict[str, Any]) -> None:
            ev_type = str(ev.get("type") or "status")
            safe_payload = _json_safe(ev)
            loop.call_soon_threadsafe(queue.put_nowait, (ev_type, safe_payload))

        def _worker() -> None:
            try:
                run_research_query(
                    prompt=req.prompt,
                    mode=req.mode,
                    session_id=req.session_id,
                    on_event=_on_event,
                    **req.connection_overrides(),
                )
            except Exception as exc:
                err_payload = _json_safe(
                    {
                        "type": "error",
                        "detail": str(exc),
                        "error_type": type(exc).__name__,
                    }
                )
                loop.call_soon_threadsafe(queue.put_nowait, ("error", err_payload))
            finally:
                loop.call_soon_threadsafe(queue.put_nowait, None)

        task = asyncio.create_task(asyncio.to_thread(_worker))

        async def _event_generator():
            try:
                while True:
                    item = await queue.get()
                    if item is None:
                        break
                    ev_type, payload = item
                    data_str = json.dumps(payload, ensure_ascii=False)
                    yield f"event: {ev_type}\ndata: {data_str}\n\n"
            finally:
                if not task.done():
                    try:
                        await task
                    except Exception:
                        pass

        return StreamingResponse(
            _event_generator(),
            media_type="text/event-stream; charset=utf-8",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    # ---- Market & Fundamentals Endpoints ----

    @application.get("/api/market/bars")
    def api_market_bars(
        symbol: str = Query(..., min_length=1),
        market: str | None = Query(None),
        days: int = Query(120, ge=1, le=3650),
        fetch_missing: bool = Query(False),
        start_date: date | None = Query(None),
        end_date: date | None = Query(None),
    ) -> JSONResponse:
        if not symbol.strip():
            raise HTTPException(status_code=422, detail="symbol must be non-empty")
        try:
            _validate_market_date_range(start_date, end_date)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        date_range = {
            "start_date": start_date.isoformat(), "end_date": end_date.isoformat(),
        } if start_date is not None and end_date is not None else {}
        mkt = market.strip().upper() if (market and market.strip()) else None
        sym, inferred_mkt = _normalize_market_symbol(symbol, mkt)
        db_path = _resolve_market_db_path()
        with _MARKET_DB_LOCK:
            with db_session(db_path) as con:
                _ensure_baseline_seeded(con)
                bars = load_bars_from_duckdb([sym], market=mkt, con=con, **date_range)
                asset = con.execute(
                    "SELECT NULLIF(NULLIF(TRIM(name), ''), symbol) FROM assets WHERE symbol = ? AND market = ?",
                    [sym, inferred_mkt],
                ).fetchone()
        name = asset[0] if asset else None
        needs_fetch = len(bars) < days
        if start_date is not None and end_date is not None:
            last_day = min(end_date, date.today())
            start_weekend = 7 - start_date.weekday() if start_date.weekday() >= 5 else 0
            end_weekend = max(last_day.weekday() - 4, 0)
            needs_fetch = False
            if (last_day - start_date).days >= start_weekend + end_weekend:
                first_weekday = start_date + timedelta(days=start_weekend)
                last_weekday = last_day - timedelta(days=end_weekend)
                needs_fetch = (
                    not bars or bars[0]["date"] > first_weekday.isoformat() or bars[-1]["date"] < last_weekday.isoformat()
                )
        if fetch_missing and needs_fetch and inferred_mkt in {"CN", "US"}:
            # Fetch outside the database lock so other views remain responsive.
            try:
                if inferred_mkt == "CN":
                    ingest_a_share_stock(
                        symbol=sym, days=days, db_path=db_path,
                        include_fundamentals=False, include_news=False,
                        **date_range,
                    )
                else:
                    fetch_range = date_range or {"start_date": date.today() - timedelta(days=days * 2)}
                    ingest_us_stock(
                        symbol=sym, db_path=db_path,
                        include_fundamentals=False, include_news=False,
                        **fetch_range,
                    )
            except (ValueError, RuntimeError) as exc:
                if not bars:
                    raise HTTPException(status_code=503, detail="日线拉取失败，请核对股票代码和市场后重试。") from exc
            else:
                with _MARKET_DB_LOCK:
                    with db_session(db_path) as con:
                        bars = load_bars_from_duckdb([sym], market=inferred_mkt, con=con, **date_range)
        if fetch_missing and bars and not name and inferred_mkt in {"CN", "US"}:
            lookup_name = lookup_cn_stock_name if inferred_mkt == "CN" else lookup_us_stock_name
            try:
                name = lookup_name(sym)
            except Exception:
                # The optional name lookup should not hide available bars.
                name = None
            if name:
                with _MARKET_DB_LOCK:
                    with db_session(db_path) as con:
                        con.execute(
                            """
                            INSERT INTO assets (symbol, market, name, updated_at)
                            VALUES (?, ?, ?, current_timestamp)
                            ON CONFLICT (symbol, market) DO UPDATE SET
                                name = excluded.name, updated_at = excluded.updated_at
                            WHERE NULLIF(NULLIF(TRIM(assets.name), ''), assets.symbol) IS NULL
                            """,
                            [sym, inferred_mkt, name],
                        )
        if not date_range and len(bars) > days:
            bars = bars[-days:]
        formatted = [
            {
                "date": b["date"],
                "trade_date": b["date"],
                "symbol": b["symbol"],
                "market": inferred_mkt,
                "open": b["open"],
                "high": b["high"],
                "low": b["low"],
                "close": b["close"],
                "volume": b.get("volume"),
                "source": b.get("source"),
            }
            for b in bars
        ]
        return JSONResponse(_json_safe({"symbol": sym, "name": name, "market": inferred_mkt, "bars": formatted}))

    @application.get("/api/market/sector")
    def api_market_sector(
        name: str | None = Query(None),
        limit: int = Query(50, ge=1, le=200),
    ) -> JSONResponse:
        if name is None:
            sec_name = "电力"
        else:
            sec_name = name.strip()
            if not sec_name:
                raise HTTPException(status_code=422, detail="Sector 'name' must be non-empty when provided")
        with _MARKET_DB_LOCK:
            with db_session(_resolve_market_db_path()) as con:
                _ensure_baseline_seeded(con)
                names = con.execute(
                    "SELECT sector_name FROM sector_snapshots UNION SELECT sector_name FROM sector_constituents"
                ).fetchall()
                matched, suggestions = match_sector_name(sec_name, [row[0] for row in names])
                if matched is None:
                    return JSONResponse({
                        "sector": sec_name,
                        "match_status": "suggestions" if suggestions else "unmatched",
                        "suggestions": suggestions,
                        "snapshots": [],
                        "constituents": [],
                    })
                snap_cur = con.execute(
                    """
                    SELECT market, sector_name, sector_code,
                           CAST(trade_date AS VARCHAR) AS trade_date,
                           change_pct, volume, turnover, leader_symbol, payload_json, source
                    FROM sector_snapshots
                    WHERE sector_name = ?
                    QUALIFY ROW_NUMBER() OVER (
                        PARTITION BY market, sector_name, trade_date
                        ORDER BY CASE source
                            WHEN 'akshare_ths' THEN 1
                            WHEN 'akshare_sina' THEN 2
                            ELSE 9
                        END
                    ) = 1
                    ORDER BY trade_date DESC
                    LIMIT ?
                    """,
                    [matched, limit],
                )
                snapshots = _rows_to_dicts(snap_cur.description, snap_cur.fetchall())

                const_cur = con.execute(
                    """
                    SELECT sector_name, symbol, name, price, change_pct, pe, pb, market_cap,
                           CAST(updated_at AS VARCHAR) AS updated_at, source
                    FROM sector_constituents
                    WHERE sector_name = ?
                    QUALIFY ROW_NUMBER() OVER (
                        PARTITION BY sector_name, symbol
                        ORDER BY updated_at DESC NULLS LAST
                    ) = 1
                    ORDER BY change_pct DESC NULLS LAST, symbol ASC
                    LIMIT ?
                    """,
                    [matched, limit],
                )
                constituents = _rows_to_dicts(const_cur.description, const_cur.fetchall())
        return JSONResponse(
            _json_safe(
                {
                    "sector": matched,
                    "match_status": "matched",
                    "suggestions": [],
                    "snapshots": snapshots,
                    "constituents": constituents,
                }
            )
        )

    @application.get("/api/market/fundamentals")
    def api_market_fundamentals(
        symbol: str = Query(..., min_length=1),
        market: str | None = Query(None),
        limit: int = Query(20, ge=1, le=100),
    ) -> JSONResponse:
        if not symbol.strip():
            raise HTTPException(status_code=422, detail="symbol must be non-empty")
        mkt = market.strip().upper() if (market and market.strip()) else None
        sym, fallback_mkt = _normalize_market_symbol(symbol, mkt)
        with _MARKET_DB_LOCK:
            with db_session(_resolve_market_db_path()) as con:
                _ensure_baseline_seeded(con)
                if mkt:
                    fund_cur = con.execute(
                        """
                        SELECT symbol, market, CAST(report_date AS VARCHAR) AS report_date,
                               pe_ttm, pb, roe, revenue, net_income, debt_ratio,
                               metrics_json, source, CAST(updated_at AS VARCHAR) AS updated_at
                        FROM fundamentals
                        WHERE UPPER(symbol) = ? AND UPPER(market) = ?
                        ORDER BY report_date DESC, updated_at DESC NULLS LAST
                        LIMIT ?
                        """,
                        [sym, mkt, limit],
                    )
                else:
                    fund_cur = con.execute(
                        """
                        SELECT symbol, market, CAST(report_date AS VARCHAR) AS report_date,
                               pe_ttm, pb, roe, revenue, net_income, debt_ratio,
                               metrics_json, source, CAST(updated_at AS VARCHAR) AS updated_at
                        FROM fundamentals
                        WHERE UPPER(symbol) = ?
                        ORDER BY report_date DESC, updated_at DESC NULLS LAST
                        LIMIT ?
                        """,
                        [sym, limit],
                    )
                fundamentals = _rows_to_dicts(fund_cur.description, fund_cur.fetchall())

                edgar_cur = con.execute(
                    """
                    SELECT cik, symbol, accession_no, form,
                           CAST(filing_date AS VARCHAR) AS filing_date,
                           CAST(report_date AS VARCHAR) AS report_date,
                           primary_doc, title, url
                    FROM edgar_filings
                    WHERE UPPER(symbol) = ?
                    ORDER BY filing_date DESC NULLS LAST
                    LIMIT ?
                    """,
                    [sym, limit],
                )
                edgar_filings = _rows_to_dicts(edgar_cur.description, edgar_cur.fetchall())

                earn_cur = con.execute(
                    """
                    SELECT symbol, CAST(report_date AS VARCHAR) AS report_date,
                           eps_estimate, eps_actual, revenue_estimate, revenue_actual,
                           source, CAST(fetched_at AS VARCHAR) AS fetched_at
                    FROM earnings_calendar
                    WHERE UPPER(symbol) = ?
                    ORDER BY report_date DESC
                    LIMIT ?
                    """,
                    [sym, limit],
                )
                earnings_calendar = _rows_to_dicts(earn_cur.description, earn_cur.fetchall())
        inferred_mkt = mkt or (fundamentals[0].get("market") if fundamentals else fallback_mkt)
        return JSONResponse(
            _json_safe(
                {
                    "symbol": sym,
                    "market": inferred_mkt,
                    "fundamentals": fundamentals,
                    "edgar_filings": edgar_filings,
                    "earnings_calendar": earnings_calendar,
                }
            )
        )

    @application.get("/api/market/news")
    def api_market_news(
        symbol: str | None = Query(None),
        sector: str | None = Query(None),
        market: str | None = Query(None),
        limit: int = Query(50, ge=1, le=200),
    ) -> JSONResponse:
        clauses: list[str] = []
        params: list[Any] = []
        mkt = market.strip().upper() if (market and market.strip()) else None
        if symbol and symbol.strip():
            clauses.append("UPPER(n.symbol) = ?")
            params.append(_normalize_symbol_for_market(symbol, mkt))
        if sector and sector.strip():
            clauses.append("n.sector ILIKE ?")
            params.append(f"%{sector.strip()}%")
        if mkt:
            clauses.append("UPPER(n.market) = ?")
            params.append(mkt)
        where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(limit)

        with _MARKET_DB_LOCK:
            with db_session(_resolve_market_db_path()) as con:
                _ensure_baseline_seeded(con)
                cur = con.execute(
                    f"""
                    SELECT n.event_id, n.symbol, n.market, n.sector,
                           CAST(n.published_at AS VARCHAR) AS published_at,
                           n.title, n.summary, n.url, n.source, n.sentiment_label, n.keywords_json,
                           a.sentiment AS analyzed_sentiment
                    FROM news_events n
                    {NEWS_SENTIMENT_JOIN}
                    {where_sql}
                    ORDER BY n.published_at DESC NULLS LAST, n.event_id
                    LIMIT ?
                    """,
                    params,
                )
                news = _rows_to_dicts(cur.description, cur.fetchall())
        for item in news:
            analyzed = item.pop("analyzed_sentiment")
            item["sentiment"] = analyzed or classify_news_sentiment(item)
            item["sentiment_source"] = "model" if analyzed else ("stored" if item["sentiment_label"] else "keyword")
        return JSONResponse(_json_safe({"news": news}))

    @application.post("/api/market/ingest")
    def api_market_ingest(req: MarketIngestRequest) -> JSONResponse:
        db_path = _resolve_market_db_path()
        try:
            date_range = {"start_date": req.start_date, "end_date": req.end_date} if req.start_date is not None else {}
            with _MARKET_DB_LOCK:
                if req.kind == "a_share_sector":
                    res = ingest_a_share_sector(
                        sector=req.sector or "电力",
                        days=req.days,
                        db_path=db_path,
                        top_constituents=req.top_constituents,
                        force=req.force,
                    )
                elif req.kind == "a_share_stock":
                    res = ingest_a_share_stock(
                        symbol=req.symbol or "",
                        days=req.days,
                        db_path=db_path,
                        force=req.force,
                        **date_range,
                    )
                elif req.kind == "us_stock":
                    # Legacy day counts only apply when no explicit range or period was chosen.
                    if not date_range and "days" in req.model_fields_set and "period" not in req.model_fields_set:
                        date_range["start_date"] = date.today() - timedelta(days=req.days * 2)
                    res = ingest_us_stock(
                        symbol=req.symbol or "",
                        period=req.period,
                        db_path=db_path,
                        force=req.force,
                        **date_range,
                    )
                elif req.kind == "sec_edgar":
                    res = ingest_sec_edgar(
                        symbol=req.symbol or "",
                        db_path=db_path,
                    )
                elif req.kind == "finnhub_news":
                    res = ingest_finnhub_news(
                        symbol=req.symbol,
                        category=req.category,
                        days=req.days,
                        db_path=db_path,
                    )
                elif req.kind == "finnhub_earnings":
                    today = date.today()
                    f_dt = req.from_date or (today - timedelta(days=7)).isoformat()
                    t_dt = req.to_date or (today + timedelta(days=14)).isoformat()
                    res = ingest_finnhub_earnings(
                        from_date=f_dt,
                        to_date=t_dt,
                        symbol=req.symbol,
                        db_path=db_path,
                    )
                else:
                    raise ValueError(f"Unsupported ingest kind: {req.kind}")
            if req.analyze_news and req.kind in {"a_share_stock", "us_stock"}:
                market = "CN" if req.kind == "a_share_stock" else "US"
                symbol, _ = _normalize_market_symbol(req.symbol or "", market)
                overrides = req.news_connection.connection_overrides() if req.news_connection else {}
                res["news_analysis"] = analyze_stock_news(db_path, market, symbol, **overrides)
            return JSONResponse(_json_safe(res))
        except SectorMatchError as exc:
            return JSONResponse({"sector": req.sector, "match_status": "suggestions", "suggestions": exc.candidates})
        except (ValueError, TypeError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    # ---- Quant Strategy, Backtest & Risk Endpoints ----

    @application.get("/api/quant/strategies")
    def api_quant_list_strategies(
        style: str | None = Query(None),
        market: str | None = Query(None),
    ) -> JSONResponse:
        with _MARKET_DB_LOCK:
            with db_session(_resolve_market_db_path()) as con:
                ensure_builtin_strategies(con=con)
                specs = list_strategies(style=style, market=market, ensure_builtins=True, con=con)
        return JSONResponse(_json_safe({"strategies": [s.to_dict() for s in specs]}))

    @application.post("/api/quant/strategies")
    def api_quant_create_strategy(payload: dict[str, Any]) -> JSONResponse:
        if not isinstance(payload, dict):
            raise HTTPException(status_code=422, detail="Strategy payload must be a JSON object")
        for req_field in ("strategy_id", "name", "style"):
            if req_field not in payload:
                raise HTTPException(status_code=422, detail=f"Missing required field: '{req_field}'")
            val = payload[req_field]
            if not isinstance(val, str) or not val.strip():
                raise HTTPException(
                    status_code=422,
                    detail=f"Field '{req_field}' must be a non-empty string",
                )
        for opt_str in ("market", "description", "source", "created_at"):
            if opt_str in payload and payload[opt_str] is not None:
                if not isinstance(payload[opt_str], str):
                    raise HTTPException(
                        status_code=422,
                        detail=f"Field '{opt_str}' must be a string",
                    )
                if opt_str in ("market", "source") and not payload[opt_str].strip():
                    raise HTTPException(
                        status_code=422,
                        detail=f"Field '{opt_str}' must be a non-empty string when provided",
                    )
        for dict_field in ("params", "rules"):
            if dict_field in payload and payload[dict_field] is not None and not isinstance(payload[dict_field], dict):
                raise HTTPException(
                    status_code=422,
                    detail=f"Field '{dict_field}' must be a JSON object",
                )
        if payload.get("description") is None:
            payload = {**payload, "description": ""}
        try:
            spec = StrategySpec.from_dict(payload)
            with _MARKET_DB_LOCK:
                with db_session(_resolve_market_db_path()) as con:
                    ensure_builtin_strategies(con=con)
                    saved = save_strategy(spec, con=con)
            return JSONResponse(_json_safe(saved.to_dict()))
        except KeyError as exc:
            raise HTTPException(status_code=422, detail=f"Missing required field: {exc}") from exc
        except (ValueError, TypeError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @application.post("/api/quant/backtest")
    def api_quant_backtest(req: QuantBacktestRequest) -> JSONResponse:
        news = None
        try:
            db_path = _resolve_market_db_path()
            market = req.market.strip().upper()
            with _MARKET_DB_LOCK:
                bars = _prepare_backtest_bars(
                    req.symbols, market, req.start_date, req.end_date, db_path, auto_fetch=req.auto_fetch,
                )
            news = _prepare_backtest_news(
                db_path, market, [req.strategy_id], bars.symbols, req.start_date, req.end_date,
                enabled=req.analyze_news,
            )
            with _MARKET_DB_LOCK, db_session(db_path) as con:
                _ensure_baseline_seeded(con)
                res = run_backtest(
                    strategy_id=req.strategy_id,
                    symbols=bars.symbols,
                    start_date=req.start_date,
                    end_date=req.end_date,
                    initial_capital=req.initial_capital,
                    seed=req.seed,
                    market=market,
                    con=con,
                )
            payload = res.to_dict()
            payload.update(bars.response_fields())
            if news is not None:
                payload.update(news_analysis=news.analysis, news_items=news.items)
            return JSONResponse(_json_safe(payload))
        except ModelNewsUnavailableError as exc:
            return _backtest_news_error(str(exc), news)
        except StrategyNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (ValueError, TypeError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @application.post("/api/quant/compare")
    def api_quant_compare(req: QuantCompareRequest) -> JSONResponse:
        news = None
        try:
            db_path = _resolve_market_db_path()
            market = req.market.strip().upper()
            with _MARKET_DB_LOCK:
                bars = _prepare_backtest_bars(
                    req.symbols, market, req.start_date, req.end_date, db_path, auto_fetch=req.auto_fetch,
                )
            news = _prepare_backtest_news(
                db_path, market, req.strategy_ids, bars.symbols, req.start_date, req.end_date,
                enabled=req.analyze_news,
            )
            with _MARKET_DB_LOCK, db_session(db_path) as con:
                _ensure_baseline_seeded(con)
                res = compare_strategies(
                    strategy_ids=req.strategy_ids,
                    symbols=bars.symbols,
                    start_date=req.start_date,
                    end_date=req.end_date,
                    initial_capital=req.initial_capital,
                    market=market,
                    seed=req.seed,
                    sort_by=req.sort_by,
                    con=con,
                )
            payload = res.to_dict()
            payload.update(bars.response_fields())
            if news is not None:
                payload.update(news_analysis=news.analysis, news_items=news.items)
                skipped = payload.get("skipped_strategies", {})
                if SENTIMENT_MOMENTUM_STRATEGY_ID in skipped:
                    skipped[SENTIMENT_MOMENTUM_STRATEGY_ID] = _backtest_news_issue(
                        skipped[SENTIMENT_MOMENTUM_STRATEGY_ID], news.analysis,
                    )
            return JSONResponse(_json_safe(payload))
        except ModelNewsUnavailableError as exc:
            return _backtest_news_error(str(exc), news)
        except StrategyNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (ValueError, TypeError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @application.post("/api/quant/portfolio-risk")
    def api_quant_portfolio_risk(req: PortfolioRiskRequest) -> JSONResponse:
        try:
            raw_holdings = list(req.holdings)
            us_syms = {
                str(h.get("symbol") or "").strip().upper()
                for h in raw_holdings
                if str(h.get("market") or "").strip().upper() == "US"
            }
            norm_holdings: list[dict[str, Any]] = []
            for h in raw_holdings:
                h_copy = dict(h)
                raw_sym = str(h_copy.get("symbol") or "").strip()
                if raw_sym:
                    h_mkt = str(h_copy.get("market") or "").strip().upper() or None
                    h_copy["symbol"] = _normalize_symbol_for_market(raw_sym, h_mkt)
                norm_holdings.append(h_copy)

            history = req.price_history
            if history is None:
                symbols = sorted(
                    {
                        str(h.get("symbol") or "").strip().upper()
                        for h in norm_holdings
                        if str(h.get("symbol") or "").strip()
                    }
                )
                history = {s: [] for s in symbols}
                if symbols:
                    if req.start_date or req.end_date:
                        end_dt = _backtest_to_date(req.end_date) if req.end_date else date.today()
                        start_dt = (
                            _backtest_to_date(req.start_date)
                            if req.start_date
                            else (end_dt - timedelta(days=max(30, req.days * 2)))
                        )
                    else:
                        end_dt = date.today()
                        start_dt = end_dt - timedelta(days=max(30, req.days * 2))
                    with _MARKET_DB_LOCK:
                        with db_session(_resolve_market_db_path()) as con:
                            _ensure_baseline_seeded(con)
                            raw_bars = load_bars_from_duckdb(
                                symbols,
                                start_date=start_dt.isoformat(),
                                end_date=end_dt.isoformat(),
                                con=con,
                            )
                            by_sym: dict[str, list[dict[str, Any]]] = {}
                            for r in raw_bars:
                                by_sym.setdefault(str(r["symbol"]).upper(), []).append(r)
                            if any(len(by_sym.get(s, [])) < 2 for s in symbols):
                                all_bars = load_bars_from_duckdb(symbols, con=con)
                                all_by_sym: dict[str, list[dict[str, Any]]] = {}
                                for r in all_bars:
                                    all_by_sym.setdefault(str(r["symbol"]).upper(), []).append(r)
                                merged: list[dict[str, Any]] = []
                                for s in symbols:
                                    win_rows = by_sym.get(s, [])
                                    merged.extend(win_rows if len(win_rows) >= 2 else all_by_sym.get(s, win_rows))
                                raw_bars = merged
                    for row in raw_bars:
                        sym = str(row["symbol"]).upper()
                        history.setdefault(sym, []).append(
                            {"date": str(row["date"]), "close": float(row["close"])}
                        )
            else:
                history = {
                    (
                        str(k).strip().upper()
                        if str(k).strip().upper() in us_syms
                        else _normalize_symbol_for_market(str(k), None)
                    ): v
                    for k, v in history.items()
                }
            res = compute_portfolio_risk(
                holdings=norm_holdings,
                price_history=history,
                benchmark_history=req.benchmark_history,
                confidence=req.confidence,
            )
            return JSONResponse(_json_safe(res))
        except (ValueError, TypeError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    # ---- Paper-Trading Endpoints ----

    @application.get("/api/paper/account")
    def api_paper_account() -> JSONResponse:
        svc = PaperAccountService()
        summary = svc.get_account_summary()
        summary["market_today"] = {market: paper_today(market) for market in ("CN", "US")}
        current_day = date.fromisoformat(summary["current_date"])
        holding_markets = {position["market"] for position in summary["positions"]}
        if holding_markets:
            next_session = _next_paper_session(holding_markets, current_day, after=True)
            summary["next_trade_dates"] = {"CN": next_session, "US": next_session}
        else:
            summary["next_trade_dates"] = {
                market: _next_paper_session({market}, current_day, after=True) for market in ("CN", "US")
            }
        summary["equity_history"] = svc.get_equity_history()
        summary["orders"] = svc.get_orders(limit=50)
        summary["fills"] = svc.get_fills(limit=50)
        return JSONResponse(_json_safe(summary))

    @application.patch("/api/paper/fees")
    def api_paper_fees(updates: dict[str, _StrictFloat]) -> JSONResponse:
        try:
            return JSONResponse(PaperAccountService().update_fee_settings(updates))
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @application.get("/api/paper/trading-dates")
    def api_paper_trading_dates(
        month: date, market: Literal["CN", "US"], purpose: Literal["advance", "reset"],
    ) -> dict[str, list[str]]:
        start = month.replace(day=1)
        end = month.replace(day=monthrange(month.year, month.month)[1])
        markets = {market}
        if purpose == "advance":
            account = PaperAccountService().get_account_summary()
            current = date.fromisoformat(account["current_date"])
            if current >= end:
                return {"dates": []}
            start = max(start, current + timedelta(days=1))
            markets = {position["market"] for position in account["positions"]} or markets
        return {"dates": list(_paper_sessions(markets, start, end))}

    @application.post("/api/paper/order")
    def api_paper_order(req: PaperOrderRequest) -> JSONResponse:
        def load_reference_bar(symbol: str, market: str, trade_date: str) -> dict[str, float] | None:
            _check_paper_session(market, trade_date)
            with _MARKET_DB_LOCK, db_session(_resolve_market_db_path()) as con:
                return _lookup_paper_bar(con, symbol, market, trade_date)

        try:
            mkt_in = req.market.strip().upper()
            norm_sym, norm_mkt = _normalize_market_symbol(req.symbol, mkt_in) if mkt_in else (req.symbol, "")
            svc = PaperAccountService()
            res = svc.submit_order(
                symbol=norm_sym,
                side=req.side,
                quantity=req.quantity,
                order_type=req.order_type,
                limit_price=req.limit_price,
                market=norm_mkt,
                trade_date=req.trade_date,
                strategy_id=req.strategy_id,
                price_limit_rate=req.price_limit_rate,
                load_reference_bar=load_reference_bar,
            )
            return JSONResponse(_json_safe(res))
        except (ValueError, TypeError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @application.post("/api/paper/advance-day")
    def api_paper_advance_day(req: PaperAdvanceDayRequest) -> JSONResponse:
        def load_market_session(
            requested_date: str, positions: set[tuple[str, str]],
        ) -> tuple[str, dict[tuple[str, str], dict[str, float]]]:
            markets = {market for _, market in positions} or {req.market}
            trade_date = _resolve_paper_session(markets, requested_date)
            with _MARKET_DB_LOCK, db_session(_resolve_market_db_path()) as con:
                if not positions and not _paper_data_dates(con, req.market, trade_date, start=trade_date):
                    raise ValueError(f"{req.market} 市场在 {trade_date} 没有实际日线行情。")
                marks = {}
                for symbol, market in sorted(positions):
                    bar = _lookup_paper_bar(con, symbol, market, trade_date)
                    if bar is None:
                        raise ValueError(f"{market} {symbol} 在 {trade_date} 没有实际日线行情，无法推进交易日。")
                    marks[(symbol, market)] = bar
                return trade_date, marks

        try:
            svc = PaperAccountService()
            res = svc.advance_day(req.new_date, load_market_session=load_market_session)
            return JSONResponse(_json_safe(res))
        except (ValueError, TypeError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @application.post("/api/paper/reset")
    def api_paper_reset(req: PaperResetRequest | None = None) -> JSONResponse:
        payload = req or PaperResetRequest()
        try:
            with _MARKET_DB_LOCK, db_session(_resolve_market_db_path()) as con:
                if payload.initial_date is None:
                    initial_date = _latest_paper_date(con, payload.market)
                else:
                    requested_date = date.fromisoformat(payload.initial_date).isoformat()
                    initial_date = _resolve_paper_session({payload.market}, requested_date)
                    if not _paper_data_dates(con, payload.market, initial_date, start=initial_date):
                        raise ValueError(f"{payload.market} 市场在 {initial_date} 没有实际日线行情。")
                if initial_date is None:
                    raise ValueError(f"{payload.market} 市场暂无可用的实际日线行情。请先在行情页面导入数据。")
            svc = PaperAccountService()
            res = svc.reset_account(
                initial_capital=payload.initial_capital,
                initial_date=initial_date,
            )
            return JSONResponse(_json_safe(res))
        except (ValueError, TypeError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    # ---- Static Web Frontend Serving ----

    assets_dir = _WEB_DIST_DIR / "assets"
    if assets_dir.is_dir():
        application.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

    def _serve_index_response() -> Response:
        index_html = _WEB_DIST_DIR / "index.html"
        if index_html.is_file():
            return FileResponse(str(index_html), media_type="text/html; charset=utf-8")
        return HTMLResponse(
            "<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'/>"
            "<link rel='icon' href='data:,'/>"
            "<title>JEVDB Stock Research</title></head>"
            "<body><div id='root'>Frontend dist not built yet.</div></body></html>",
            status_code=200,
        )

    @application.get("/", include_in_schema=False)
    def spa_root() -> Response:
        return _serve_index_response()

    @application.get("/{full_path:path}", include_in_schema=False)
    def spa_fallback(full_path: str) -> Response:
        if full_path == "api" or full_path.startswith("api/"):
            raise HTTPException(status_code=404, detail=f"Not Found: /{full_path}")
        candidate = (_WEB_DIST_DIR / full_path).resolve()
        try:
            candidate.relative_to(_WEB_DIST_DIR.resolve())
        except ValueError:
            raise HTTPException(status_code=404, detail="Not Found")
        if full_path and candidate.is_file():
            return FileResponse(str(candidate))
        return _serve_index_response()

    return application


app = create_app()
