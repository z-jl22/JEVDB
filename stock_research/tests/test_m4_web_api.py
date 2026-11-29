"""M4 tests: FastAPI REST + SSE backend, concurrent DuckDB safety, and Playwright UI E2E."""

from __future__ import annotations

import importlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient

from stock_research.api.app import create_app
from stock_research.quant.ledger import PaperAccountService
from stock_research.storage.schema import db_session

api_module = importlib.import_module("stock_research.api.app")

CHROMIUM_BIN = os.getenv("JEVDB_TEST_CHROMIUM") or shutil.which("chromium")


@pytest.fixture()
def isolated_api_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    rt = tmp_path / "runtime"
    rt.mkdir(parents=True, exist_ok=True)
    db_path = rt / "market_research.duckdb"
    ledger_path = rt / "paper_ledger.duckdb"
    strat_dir = rt / "strategies"
    strat_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("STOCK_RESEARCH_RUNTIME_DIR", str(rt))
    monkeypatch.setenv("STOCK_RESEARCH_CACHE_DIR", str(rt / "cache"))
    monkeypatch.setenv("STOCK_RESEARCH_DB_PATH", str(db_path))
    monkeypatch.setenv("STOCK_RESEARCH_LEDGER_DB_PATH", str(ledger_path))
    monkeypatch.setenv("STOCK_RESEARCH_STRATEGY_DIR", str(strat_dir))
    monkeypatch.setenv("JEVDB_MARKET_DB", str(db_path))
    monkeypatch.setenv("JEVDB_PAPER_LEDGER_DB", str(ledger_path))
    return {
        "runtime": rt,
        "db_path": db_path,
        "ledger_path": ledger_path,
        "strategy_dir": strat_dir,
    }


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _parse_sse_events(body: str) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    for block in body.strip().split("\n\n"):
        if not block.strip():
            continue
        ev_name = "message"
        data_lines: list[str] = []
        for line in block.splitlines():
            if line.startswith("event:"):
                ev_name = line.split(":", 1)[1].strip()
            elif line.startswith("data:"):
                data_lines.append(line.split(":", 1)[1].strip())
        if data_lines:
            events.append((ev_name, json.loads("\n".join(data_lines))))
    return events


# ---------------------------------------------------------------------------
# 1. Health, Static SPA Serving & Error Routing
# ---------------------------------------------------------------------------


def test_health_favicon_and_spa_routes(isolated_api_env: dict[str, Path]) -> None:
    app = create_app()
    with TestClient(app) as client:
        r_health = client.get("/api/health")
        assert r_health.status_code == 200
        h = r_health.json()
        assert h["status"] == "ok"
        assert h["jevdb_version"] == "0.1.0"
        assert h["duckdb_version"] == "1.4.3"

        r_fav = client.get("/favicon.ico")
        assert r_fav.status_code == 204

        r_root = client.get("/")
        assert r_root.status_code == 200
        assert "text/html" in r_root.headers.get("content-type", "")
        assert "id=\"root\"" in r_root.text or "id='root'" in r_root.text

        r_api_404 = client.get("/api/does_not_exist")
        assert r_api_404.status_code == 404


# ---------------------------------------------------------------------------
# 2. Market Data Endpoints, Deduplication & Offline Mocked Ingest
# ---------------------------------------------------------------------------


def test_market_bars_unknown_sector_dedup_fundamentals_news(
    isolated_api_env: dict[str, Path],
) -> None:
    app = create_app()
    with TestClient(app) as client:
        # Seed duplicate sector snapshots & constituents from two sources + fundamentals + news
        with db_session(isolated_api_env["db_path"]) as con:
            con.execute(
                """
                INSERT INTO sector_snapshots VALUES
                ('CN', '电力', 'BK0428', DATE '2025-05-15', 2.10, 1100000, 95000000, '600900', '{}', 'akshare_sina'),
                ('CN', '电力', 'BK0428', DATE '2025-05-15', 2.35, 1200000, 98000000, '600900', '{}', 'akshare_ths')
                """
            )
            con.execute(
                """
                INSERT INTO sector_constituents VALUES
                ('电力', '600900', '长江电力', 29.50, 1.80, 18.2, 2.5, 7200e8, TIMESTAMP '2025-05-15 09:30:00', 'akshare_ths'),
                ('电力', '600900', '长江电力', 29.88, 2.15, 18.4, 2.52, 7280e8, TIMESTAMP '2025-05-15 15:00:00', 'akshare_sina'),
                ('电力', '600011', '华能国际', 7.45, 0.95, 14.1, 1.3, 1100e8, TIMESTAMP '2025-05-15 15:00:00', 'akshare_ths')
                """
            )
            con.execute(
                """
                INSERT INTO fundamentals VALUES
                ('000858', 'CN', DATE '2025-03-31', 16.5, 3.8, 0.23, 320e8, 120e8, 0.25, '{}', 'akshare_em', TIMESTAMP '2025-05-15 10:00:00')
                """
            )
            con.executemany(
                """
                INSERT INTO news_events (event_id, symbol, market, title, summary, sentiment_label)
                VALUES (?, '000858', 'CN', ?, ?, ?)
                """,
                [
                    ("positive", "公司公告", "公司宣布回购", None),
                    ("negative", "公司违约", "", None),
                    ("neutral", "有回购也有减持", "", None),
                    ("prelabeled", "公司宣布回购", "", "bearish"),
                ],
            )

        r_bars = client.get("/api/market/bars", params={"symbol": "000858", "market": "CN", "days": 30})
        assert r_bars.status_code == 200
        assert r_bars.json()["name"] == "五粮液"
        bars = r_bars.json()["bars"]
        assert len(bars) >= 5
        dates = [b["date"] for b in bars]
        assert dates == sorted(set(dates))

        # Unknown symbol must return 200 with [] (never 500)
        r_unk = client.get("/api/market/bars", params={"symbol": "UNKNOWN_999", "market": "CN"})
        assert r_unk.status_code == 200
        assert r_unk.json()["bars"] == []

        # Deduplicated sector snapshots & constituents
        r_sec = client.get("/api/market/sector", params={"name": "电力"})
        assert r_sec.status_code == 200
        sec_data = r_sec.json()
        assert len(sec_data["snapshots"]) == 1
        assert sec_data["snapshots"][0]["source"] == "akshare_ths"
        for alias in ("电力行业", "Ａ股 电力板块", "new_dlhy"):
            result = client.get("/api/market/sector", params={"name": alias}).json()
            assert result["sector"] == "电力" and result["constituents"] == sec_data["constituents"]
        assert sec_data["snapshots"][0]["change_pct"] == pytest.approx(2.35)
        assert len(sec_data["constituents"]) == 2
        cj = [c for c in sec_data["constituents"] if c["symbol"] == "600900"][0]
        assert cj["price"] == pytest.approx(29.88)
        assert cj["source"] == "akshare_sina"

        r_fund = client.get("/api/market/fundamentals", params={"symbol": "000858", "market": "CN"})
        assert r_fund.status_code == 200
        assert r_fund.json()["fundamentals"][0]["pe_ttm"] == pytest.approx(16.5)

        r_news = client.get("/api/market/news", params={"symbol": "000858", "limit": 20})
        assert r_news.status_code == 200
        news_items = r_news.json()["news"]
        assert isinstance(news_items, list) and len(news_items) >= 1
        sentiment_by_id = {item["event_id"]: item["sentiment"] for item in news_items}
        assert {event: sentiment_by_id[event] for event in ("positive", "negative", "neutral", "prelabeled")} == {
            "positive": "positive", "negative": "negative", "neutral": "neutral", "prelabeled": "negative",
        }
        with db_session(isolated_api_env["db_path"]) as con:
            assert con.execute("SELECT sentiment_label FROM news_events WHERE event_id = 'positive'").fetchone() == (None,)


@pytest.mark.parametrize(("market", "symbol", "collector"), [
    ("CN", "600519", "ingest_a_share_stock"),
    ("US", "AAPL", "ingest_us_stock"),
])
def test_market_bars_fills_requested_count_when_enabled(
    isolated_api_env: dict[str, Path], monkeypatch: pytest.MonkeyPatch,
    market: str, symbol: str, collector: str,
) -> None:
    calls = []
    name_calls = []

    def lookup_name(ticker: str) -> str:
        name_calls.append(ticker)
        return "示例股票"

    def ingest(**kwargs: Any) -> dict[str, int]:
        calls.append(kwargs)
        assert kwargs["symbol"] == symbol
        assert not kwargs["include_fundamentals"] and not kwargs["include_news"]
        with db_session(kwargs["db_path"]) as con:
            con.execute(
                "INSERT INTO market_bars VALUES (?, ?, ?, 10, 12, 9, 11, 100, 1100, 'test')",
                [symbol, market, date(2025, 5, 14) + timedelta(days=len(calls))],
            )
        return {"bars": 1}

    monkeypatch.setattr(api_module, collector, ingest)
    monkeypatch.setattr(api_module, f"lookup_{market.lower()}_stock_name", lookup_name)
    params = {"symbol": symbol, "market": market}
    with TestClient(create_app()) as client:
        assert client.get("/api/market/bars", params=params).json()["bars"] == []
        assert not calls

        for days, call_count in [(1, 1), (2, 2), (2, 2), (1, 2)]:
            result = client.get("/api/market/bars", params={**params, "days": days, "fetch_missing": "true"})
            assert result.status_code == 200
            assert result.json()["name"] == "示例股票"
            bars = result.json()["bars"]
            assert len(bars) == days
            assert bars[-1]["date"] == (date(2025, 5, 14) + timedelta(days=call_count)).isoformat()
            assert len(calls) == call_count
        assert name_calls == [symbol]


@pytest.mark.parametrize(("market", "symbol", "collector", "kind"), [
    ("CN", "600519", "ingest_a_share_stock", "a_share_stock"),
    ("US", "AAPL", "ingest_us_stock", "us_stock"),
])
def test_market_date_range_filters_and_fetches_inclusive_dates(
    isolated_api_env: dict[str, Path], monkeypatch: pytest.MonkeyPatch,
    market: str, symbol: str, collector: str, kind: str,
) -> None:
    calls = []

    def ingest(**kwargs: Any) -> dict[str, int]:
        calls.append(kwargs)
        with db_session(kwargs["db_path"]) as con:
            con.executemany(
                "INSERT OR IGNORE INTO market_bars VALUES (?, ?, ?, 10, 12, 9, 11, 100, 1100, 'test')",
                [(symbol, market, date(2025, 5, day)) for day in range(12, 17)],
            )
        return {"bars": 5}

    monkeypatch.setattr(api_module, collector, ingest)
    with db_session(isolated_api_env["db_path"]) as con:
        con.execute("INSERT INTO assets (symbol, market, name) VALUES (?, ?, '示例股票')", [symbol, market])
        con.execute("INSERT INTO market_bars VALUES (?, ?, '2025-05-14', 10, 12, 9, 11, 100, 1100, 'test')", [symbol, market])
    interval = {"start_date": "2025-05-13", "end_date": "2025-05-15"}
    params = {"symbol": symbol, "market": market, **interval}
    with TestClient(create_app()) as client:
        cached = client.get("/api/market/bars", params=params).raise_for_status().json()
        assert [bar["date"] for bar in cached["bars"]] == ["2025-05-14"]
        assert not calls
        for _ in range(2):
            fetched = client.get("/api/market/bars", params={**params, "days": 1, "fetch_missing": True}).raise_for_status().json()
            assert [bar["date"] for bar in fetched["bars"]] == ["2025-05-13", "2025-05-14", "2025-05-15"]
        assert len(calls) == 1
        assert {key: calls[0][key] for key in interval} == interval
        manual = client.post("/api/market/ingest", json={"kind": kind, "symbol": symbol, **interval})
        assert manual.status_code == 200, manual.text
        assert {key: calls[1][key] for key in interval} == {key: date.fromisoformat(value) for key, value in interval.items()}
        reversed_range = {"start_date": interval["end_date"], "end_date": interval["start_date"]}
        assert client.get("/api/market/bars", params={**params, **reversed_range}).status_code == 422
        assert client.post("/api/market/ingest", json={"kind": kind, "symbol": symbol, "start_date": interval["start_date"]}).status_code == 422


def test_sector_query_suggests_candidates_without_combining_boards(isolated_api_env: dict[str, Path]) -> None:
    with TestClient(create_app()) as client:
        with db_session(isolated_api_env["db_path"]) as con:
            con.executemany(
                "INSERT INTO sector_constituents (sector_name, symbol, name, source) VALUES (?, ?, ?, 'test')",
                [("光伏设备", "600101", "设备股"), ("光伏发电", "600102", "发电股")],
            )
        ambiguous = client.get("/api/market/sector", params={"name": "光伏"}).json()
        assert ambiguous["match_status"] == "suggestions"
        assert set(ambiguous["suggestions"]) == {"光伏设备", "光伏发电"}
        assert ambiguous["constituents"] == []
        typo = client.get("/api/market/sector", params={"name": "光伏设背"}).json()
        assert "光伏设备" in typo["suggestions"] and not typo["constituents"]
        selected = client.get("/api/market/sector", params={"name": "光伏设备板块"}).json()
        assert selected["sector"] == "光伏设备"
        assert [stock["symbol"] for stock in selected["constituents"]] == ["600101"]


def test_sector_sync_returns_online_candidates(monkeypatch: pytest.MonkeyPatch, isolated_api_env: dict[str, Path]) -> None:
    import pandas as pd

    from stock_research.storage.ingest import akshare_cn

    monkeypatch.setattr(akshare_cn.ak, "stock_board_industry_summary_ths", lambda: pd.DataFrame({"板块": ["光伏设备", "光伏发电"]}))
    monkeypatch.setattr(akshare_cn.ak, "stock_sector_spot", lambda **_: pd.DataFrame())
    with TestClient(create_app()) as client:
        response = client.post("/api/market/ingest", json={"kind": "a_share_sector", "sector": "光伏板块"})
        assert response.status_code == 200
        result = response.json()
        assert result["match_status"] == "suggestions"
        assert set(result["suggestions"]) == {"光伏设备", "光伏发电"}


def test_existing_market_database_adds_news_analysis_table(isolated_api_env: dict[str, Path]) -> None:
    with db_session(isolated_api_env["db_path"], init=True) as con:
        con.execute("DROP TABLE news_sentiment_analysis")
        con.execute(
            "INSERT INTO news_events (event_id, market, symbol, title) VALUES ('old-news', 'CN', '601318', '公司宣布回购')"
        )

    with TestClient(create_app()) as client:
        response = client.get("/api/market/news", params={"symbol": "601318", "market": "CN"})
        assert response.status_code == 200
        existing = next(item for item in response.json()["news"] if item["event_id"] == "old-news")
        assert existing["sentiment"] == "positive"


@pytest.mark.parametrize(("kind", "market", "symbol", "collector"), [
    ("a_share_stock", "CN", "600519", "ingest_a_share_stock"),
    ("us_stock", "US", "AAPL", "ingest_us_stock"),
])
def test_stock_ingest_analyzes_news_and_reuses_results(
    isolated_api_env: dict[str, Path], monkeypatch: pytest.MonkeyPatch,
    kind: str, market: str, symbol: str, collector: str,
) -> None:
    labels = {"a": "positive", "b": "negative", "c": "neutral", "d": "insufficient"}
    requests = []

    def ingest(**kwargs: Any) -> dict[str, Any]:
        with db_session(kwargs["db_path"]) as con:
            con.executemany(
                "INSERT OR IGNORE INTO news_events (event_id, market, symbol, title) VALUES (?, ?, ?, ?)",
                [(event, market, symbol, f"无关键词的消息 {event}") for event in labels],
            )
        return {"status": "success", "rows_written": len(labels)}

    def post(url: str, **kwargs: Any) -> httpx.Response:
        requests.append(url)
        assert kwargs["headers"]["Authorization"] == "Bearer test-news-key"
        assert kwargs["timeout"].read == 90
        assert kwargs["timeout"].connect == 5
        payload = kwargs["json"]
        assert payload["model"] == "vendor/news-model"
        context = json.loads(payload["messages"][1]["content"])
        assert context["symbol"] == symbol and context["market"] == market
        assert len(context["items"]) == len(labels)
        assert [item["id"] for item in context["items"]] == list(range(len(labels)))
        answers = list(labels.values())
        if market == "CN":
            answers = [{"id": i, "sentiment": answers[i]} for i in reversed(range(len(answers)))]
        return httpx.Response(200, request=httpx.Request("POST", url), json={
            "choices": [{"message": {"content": json.dumps({"answers": answers})}}],
        })

    monkeypatch.setattr(api_module, collector, ingest)
    monkeypatch.setattr("stock_research.storage.news_sentiment.httpx.post", post)
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "https://server.example/v1")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-server-key")
    monkeypatch.setenv("JEVDB_LLM_TIMEOUT", "90")
    body = {"kind": kind, "symbol": symbol, "analyze_news": True}
    connection = {"base_url": "https://custom.example/v1/", "model": "vendor/news-model"}
    with TestClient(create_app()) as client:
        missing_key = client.post("/api/market/ingest", json={**body, "news_connection": connection})
        assert missing_key.json()["news_analysis"]["status"] == "unconfigured"
        assert not requests
        connection["api_key"] = "test-news-key"
        for count in (4, 0):
            result = client.post("/api/market/ingest", json={**body, "news_connection": connection})
            assert result.status_code == 200, result.text
            assert result.json()["news_analysis"]["analyzed"] == count
        assert requests == ["https://custom.example/v1/chat/completions"]
        news = client.get("/api/market/news", params={"symbol": symbol, "market": market}).json()["news"]
        assert {item["event_id"]: item["sentiment"] for item in news} == labels
        assert all(item["sentiment_source"] == "model" and item["sentiment_label"] is None for item in news)


def test_quant_batches_news_once_and_uses_only_news_available_at_close(
    isolated_api_env: dict[str, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    symbols = ["600001", "600002"]
    strategy_id = "cn_daily_momentum_sentiment"
    payload = {
        "symbols": symbols, "start_date": "2025-06-02", "end_date": "2025-06-05", "analyze_news": True,
    }
    with db_session(isolated_api_env["db_path"]) as con:
        con.executemany(
            """INSERT INTO market_bars (symbol, market, trade_date, open, high, low, close, volume, source)
            VALUES (?, 'CN', ?, 10, 11, 9, 10, 1000000, 'test')""",
            [(symbol, f"2025-06-0{day}") for symbol in symbols for day in range(2, 6)],
        )
        con.executemany(
            """INSERT INTO news_events (event_id, market, symbol, published_at, title, summary)
            VALUES (?, ?, ?, ?, ?, '')""",
            [
                ("cached", "CN", "600001", "2025-05-31T13:00:00", "cached article"),
                ("afternoon", "CN", "600002", "2025-06-02T14:00:00", "公司亏损"),
                ("after-close", "CN", "600001", "2025-06-02T16:00:00", "利润下滑"),
                ("later", "CN", "600002", "2025-06-04T14:00:00", "later negative article"),
                ("future", "CN", "600001", "2025-06-06T14:00:00", "outside requested dates"),
                ("other-market", "US", "600001", "2025-06-02T14:00:00", "outside requested market"),
                ("other-symbol", "CN", "600003", "2025-06-02T14:00:00", "outside requested symbols"),
            ],
        )
        con.execute(
            """INSERT INTO news_sentiment_analysis VALUES ('cached', 'CN', '600001', 'cached article', '', 'negative')"""
        )
        con.execute("UPDATE news_events SET sentiment_label = 'positive' WHERE event_id = 'afternoon'")

    calls = []

    def post(url: str, **kwargs: Any) -> httpx.Response:
        calls.append(url)
        assert kwargs["headers"]["Authorization"] == "Bearer fixture-key"
        context = json.loads(kwargs["json"]["messages"][1]["content"])
        assert context["market"] == "CN"
        assert [(item["symbol"], item["title"]) for item in context["items"]] == [
            ("600002", "公司亏损"), ("600001", "利润下滑"), ("600002", "later negative article"),
        ]
        return httpx.Response(200, request=httpx.Request("POST", url), json={
            "choices": [{"message": {"content": json.dumps({"answers": ["positive", "positive", "negative"]})}}],
        })

    monkeypatch.setattr("stock_research.storage.news_sentiment.httpx.post", post)
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "https://model.example/v1")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "fixture-key")
    with TestClient(create_app()) as client:
        no_model = client.post("/api/quant/backtest", json={**payload, "strategy_id": strategy_id, "analyze_news": False})
        assert no_model.status_code == 200 and "news_analysis" not in no_model.json()
        assert not no_model.json()["trades"]
        assert no_model.json()["assumptions"]["model_news_coverage"] == {"days_with_labels": 1, "days_checked": 6}

        compared = client.post(
            "/api/quant/compare", json={**payload, "strategy_ids": [strategy_id, "cn_mean_reversion_daily"]},
        )
        assert compared.status_code == 200, compared.text
        assert compared.json()["news_analysis"] == {
            "status": "complete", "total": 4, "analyzed": 3, "insufficient": 0, "cached": 1, "excluded": 0,
        }
        result = compared.json()["results"][strategy_id]
        buys = {
            trade["symbol"]: trade["date"] for trade in result["trades"]
            if trade["status"] == "FILLED" and trade["side"] == "BUY"
        }
        assert buys == {"600001": "2025-06-04", "600002": "2025-06-03"}

        cached = client.post("/api/quant/backtest", json={**payload, "strategy_id": strategy_id})
        assert cached.status_code == 200, cached.text
        assert cached.json()["news_analysis"] == {"status": "complete", "total": 4, "analyzed": 0, "cached": 4, "excluded": 0}
        assert cached.json()["reproducibility_hash"] == result["reproducibility_hash"]
        assert calls == ["https://model.example/v1/chat/completions"]


def test_quant_news_requires_a_model_and_limits_a_run_to_one_batch(
    isolated_api_env: dict[str, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("stock_research.storage.news_sentiment.fetch_historical_cn_news", lambda *_: ([], False))
    with db_session(isolated_api_env["db_path"]) as con:
        con.executemany(
            """INSERT INTO news_events (event_id, market, symbol, published_at, title)
            VALUES (?, 'CN', '000858', '2025-04-24T12:00:00', '无关键词的消息')""",
            [(f"batch-{idx:02}",) for idx in range(22)],
        )
        con.execute("""INSERT INTO news_events (event_id, market, symbol, published_at, title)
            VALUES ('out-of-window', 'CN', '601318', '2025-06-01T12:00:00', '区间外的新闻')""")

    payload = {
        "strategy_id": "cn_daily_momentum_sentiment", "symbols": ["000858"],
        "start_date": "2025-04-24", "end_date": "2025-05-15", "analyze_news": True,
    }
    calls = []

    def post(url: str, **kwargs: Any) -> httpx.Response:
        context = json.loads(kwargs["json"]["messages"][1]["content"])
        calls.append(len(context["items"]))
        if len(calls) == 1:
            return httpx.Response(503, request=httpx.Request("POST", url))
        return httpx.Response(200, request=httpx.Request("POST", url), json={
            "choices": [{"message": {"content": json.dumps({"answers": ["insufficient"] + ["neutral"] * 19})}}],
        })

    monkeypatch.setattr("stock_research.storage.news_sentiment.httpx.post", post)
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "https://model.example/v1")
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    with TestClient(create_app()) as client:
        missing = client.post("/api/quant/backtest", json=payload)
        assert missing.status_code == 422
        assert "配置模型连接和 API Key" in missing.json()["detail"]
        price_id = "cn_daily_price_momentum"
        comparison = {**payload, "strategy_ids": [price_id, payload["strategy_id"]]}
        price_only = client.post("/api/quant/backtest", json={**payload, "strategy_id": price_id}).raise_for_status().json()
        assert price_only["metrics"]["total_trades"] > 0 and "news_analysis" not in price_only
        partial = client.post("/api/quant/compare", json=comparison).raise_for_status().json()
        assert partial["strategy_ids"] == [price_id]
        assert "配置模型连接和 API Key" in partial["skipped_strategies"][payload["strategy_id"]]
        assert not calls
        monkeypatch.setenv("DEEPSEEK_API_KEY", "fixture-key")
        no_news = client.post("/api/quant/backtest", json={
            **payload, "symbols": ["601318"], "end_date": "2025-04-25",
        })
        assert no_news.status_code == 422
        assert "已按所选股票和回测日期搜索" in no_news.json()["detail"]
        assert no_news.json()["news_items"] == []
        assert not calls
        unavailable = client.post("/api/quant/compare", json=comparison).raise_for_status().json()
        assert unavailable["news_analysis"]["status"] == "unavailable"
        assert unavailable["news_analysis"]["excluded"] == 23
        assert unavailable["strategy_ids"] == [price_id]
        assert all(row["analysis_status"] == "pending" and row["sentiment"] is None for row in unavailable["news_items"])
        analyzed = client.post("/api/quant/backtest", json=payload)
        assert analyzed.status_code == 200, analyzed.text
        assert analyzed.json()["news_analysis"] == {
            "status": "complete", "total": 23, "analyzed": 20, "insufficient": 1, "cached": 0, "excluded": 4,
        }
        coverage = analyzed.json()["assumptions"]["model_news_coverage"]
        assert 0 < coverage["days_with_labels"] < coverage["days_checked"]
        assert calls == [20, 20]


def test_quant_collects_and_reuses_historical_news_for_missing_symbol(
    isolated_api_env: dict[str, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    symbol = "600938"
    strategy = "cn_daily_momentum_sentiment"
    with db_session(isolated_api_env["db_path"]) as con:
        con.executemany(
            """INSERT INTO market_bars (symbol, market, trade_date, open, high, low, close, volume, source)
            VALUES (?, 'CN', ?, 10, 11, 9, 10, 1000000, 'test')""",
            [(symbol, f"2025-06-0{day}") for day in range(2, 6)],
        )
        con.execute("""INSERT INTO news_events (event_id, market, symbol, published_at, title)
            VALUES ('recent-news', 'CN', ?, '2025-11-11T12:00:00', '区间外的近期新闻')""", [symbol])

    searches = []
    model_batches = []

    def lookup(code: str) -> str:
        assert code == symbol
        return "中国海油"

    def search(query: str) -> list[dict[str, str]]:
        searches.append(query)
        return [
            {"title": title, "url": f"https://example.com/{idx}", "published_at": stamp}
            for idx, (title, stamp) in enumerate([
                ("入选的历史新闻", "Tue, 03 Jun 2025 01:00:00 GMT"),
                ("早于回测区间", "Sun, 01 Jun 2025 01:00:00 GMT"),
                ("北京时间已超出区间", "Thu, 05 Jun 2025 16:01:00 GMT"),
                ("最后一天收盘后", "Thu, 05 Jun 2025 09:00:00 GMT"),
                ("缺少发布时间", ""),
            ])
        ]

    def post(url: str, **kwargs: Any) -> httpx.Response:
        context = json.loads(kwargs["json"]["messages"][1]["content"])
        model_batches.append([(item["symbol"], item["title"]) for item in context["items"]])
        return httpx.Response(200, request=httpx.Request("POST", url), json={
            "choices": [{"message": {"content": '{"answers":["positive"]}'}}],
        })

    monkeypatch.setattr("stock_research.storage.ingest.historical_news_cn.lookup_cn_stock_name", lookup)
    monkeypatch.setattr("stock_research.storage.ingest.historical_news_cn._google_news", search)
    monkeypatch.setattr("stock_research.storage.news_sentiment.httpx.post", post)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "fixture-key")
    payload = {
        "symbols": [f"{symbol}.SH"], "start_date": "2025-06-02", "end_date": "2025-06-05", "analyze_news": True,
    }
    with TestClient(create_app()) as client:
        compared = client.post("/api/quant/compare", json={**payload, "strategy_ids": [strategy]})
        assert compared.status_code == 200, compared.text
        data = compared.json()
        assert (data["start_date"], data["end_date"]) == (payload["start_date"], payload["end_date"])
        assert data["news_analysis"] == {
            "status": "complete", "analyzed": 1, "insufficient": 0, "total": 1, "cached": 0, "excluded": 0,
            "fetched": 2, "fetch_errors": 0,
        }
        assert data["results"][strategy]["assumptions"]["model_news_coverage"] == {
            "days_with_labels": 2, "days_checked": 3,
        }
        after_close, analyzed = data["news_items"]
        assert after_close["title"] == "最后一天收盘后"
        assert after_close["analysis_status"] == "outside_window"
        assert after_close["sentiment"] is None and after_close["fetched"] is True
        assert analyzed["title"] == "入选的历史新闻"
        assert analyzed["published_at"] == "2025-06-03 09:00:00"
        assert analyzed["url"] == "https://example.com/0"
        assert analyzed["symbol"] == symbol and analyzed["fetched"] is True
        assert analyzed["analysis_status"] == "analyzed" and analyzed["sentiment"] == "positive"
        cached = client.post("/api/quant/backtest", json={**payload, "strategy_id": strategy}).raise_for_status().json()
        assert cached["news_analysis"]["cached"] == 1
        assert cached["news_analysis"]["analyzed"] == 0
        assert cached["news_items"][1]["analysis_status"] == "cached"
        assert cached["news_items"][1]["fetched"] is False
    assert searches == ['"中国海油" after:2025-06-01 before:2025-06-07']
    assert model_batches == [[(symbol, "入选的历史新闻")]]


def test_market_ingest_dispatch_and_validation(
    isolated_api_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    def _fake_sector(**kwargs: Any) -> dict[str, Any]:
        calls.append(("a_share_sector", kwargs))
        return {"status": "ok", "rows_written": 12, "sector": kwargs["sector"]}

    def _fake_cn(**kwargs: Any) -> dict[str, Any]:
        calls.append(("a_share_stock", kwargs))
        return {"status": "ok", "rows_written": 20, "symbol": kwargs["symbol"]}

    def _fake_us(**kwargs: Any) -> dict[str, Any]:
        calls.append(("us_stock", kwargs))
        return {"status": "ok", "rows_written": 15, "symbol": kwargs["symbol"]}

    def _fake_edgar(**kwargs: Any) -> dict[str, Any]:
        calls.append(("sec_edgar", kwargs))
        return {"status": "ok", "rows_written": 5, "symbol": kwargs["symbol"]}

    def _fake_fh_news(**kwargs: Any) -> dict[str, Any]:
        calls.append(("finnhub_news", kwargs))
        return {"status": "ok", "rows_written": 8}

    def _fake_fh_earn(**kwargs: Any) -> dict[str, Any]:
        calls.append(("finnhub_earnings", kwargs))
        return {"status": "ok", "rows_written": 4}

    monkeypatch.setattr(api_module, "ingest_a_share_sector", _fake_sector)
    monkeypatch.setattr(api_module, "ingest_a_share_stock", _fake_cn)
    monkeypatch.setattr(api_module, "ingest_us_stock", _fake_us)
    monkeypatch.setattr(api_module, "ingest_sec_edgar", _fake_edgar)
    monkeypatch.setattr(api_module, "ingest_finnhub_news", _fake_fh_news)
    monkeypatch.setattr(api_module, "ingest_finnhub_earnings", _fake_fh_earn)

    app = create_app()
    with TestClient(app) as client:
        for body in (
            {"kind": "a_share_sector", "sector": "电力", "days": 5},
            {"kind": "a_share_stock", "symbol": "000858", "days": 10},
            {"kind": "us_stock", "symbol": "AAPL", "period": "1mo"},
            {"kind": "us_stock", "symbol": "AAPL", "days": 250},
            {"kind": "sec_edgar", "symbol": "AAPL"},
            {"kind": "finnhub_news", "symbol": "AAPL", "days": 7},
            {"kind": "finnhub_earnings", "from_date": "2025-05-01", "to_date": "2025-05-15"},
        ):
            res = client.post("/api/market/ingest", json=body)
            assert res.status_code == 200, res.text
            assert res.json()["status"] == "ok"

        assert [c[0] for c in calls] == [
            "a_share_sector",
            "a_share_stock",
            "us_stock",
            "us_stock",
            "sec_edgar",
            "finnhub_news",
            "finnhub_earnings",
        ]
        assert calls[2][1]["period"] == "1mo" and "start_date" not in calls[2][1]
        assert calls[3][1]["start_date"] == date.today() - timedelta(days=500)

        # Missing symbol or unknown kind -> 422
        assert client.post("/api/market/ingest", json={"kind": "a_share_stock"}).status_code == 422
        assert client.post("/api/market/ingest", json={"kind": "unknown_source"}).status_code == 422


# ---------------------------------------------------------------------------
# 3. Quant Strategy CRUD, Backtest, Compare & Portfolio Risk
# ---------------------------------------------------------------------------


def test_quant_strategies_backtest_compare_and_risk(
    isolated_api_env: dict[str, Path],
) -> None:
    app = create_app()
    with TestClient(app) as client:
        r_list = client.get("/api/quant/strategies")
        assert r_list.status_code == 200
        ids = {s["strategy_id"] for s in r_list.json()["strategies"]}
        assert {"value_quality_margin_of_safety", "cn_daily_price_momentum", "cn_daily_momentum_sentiment"}.issubset(ids)

        new_strat = {
            "strategy_id": "m4_test_mom",
            "name": "M4 Test Momentum",
            "style": "quant_daily",
            "market": "CN",
            "description": "M4 API test strategy",
            "params": {"position_weight": 0.3},
            "rules": {
                "buy": {"field": "momentum_return", "op": ">", "value": 0.0},
                "sell": {"field": "momentum_return", "op": "<", "value": 0.0},
            },
            "source": "agent",
        }
        r_create = client.post("/api/quant/strategies", json=new_strat)
        assert r_create.status_code == 200
        assert r_create.json()["strategy_id"] == "m4_test_mom"

        # Invalid strategy spec -> 422 (bad id, null fields, empty strings, non-strings)
        r_bad_strat = client.post("/api/quant/strategies", json={"strategy_id": "bad id!", "name": "Bad"})
        assert r_bad_strat.status_code == 422
        assert (
            client.post(
                "/api/quant/strategies",
                json={"strategy_id": None, "name": None, "style": None},
            ).status_code
            == 422
        )
        assert (
            client.post(
                "/api/quant/strategies",
                json={"strategy_id": "   ", "name": "Empty ID", "style": "value"},
            ).status_code
            == 422
        )
        assert (
            client.post(
                "/api/quant/strategies",
                json={"strategy_id": 123, "name": "Numeric ID", "style": "value"},
            ).status_code
            == 422
        )

        # NaN / Infinity JSON payloads must return 422 cleanly (never 500)
        r_nan_bt = client.post(
            "/api/quant/backtest",
            content=b'{"strategy_id":"cn_daily_price_momentum","symbols":["000858"],"start_date":"2025-04-24","end_date":"2025-05-15","initial_capital":NaN}',
            headers={"Content-Type": "application/json"},
        )
        assert r_nan_bt.status_code == 422
        assert isinstance(r_nan_bt.json().get("detail"), list)

        r_inf_reset = client.post(
            "/api/paper/reset",
            content=b'{"initial_capital":Infinity}',
            headers={"Content-Type": "application/json"},
        )
        assert r_inf_reset.status_code == 422
        assert isinstance(r_inf_reset.json().get("detail"), list)

        r_nan_order = client.post(
            "/api/paper/order",
            content=b'{"symbol":"000858","side":"BUY","quantity":100,"order_type":"limit","limit_price":NaN}',
            headers={"Content-Type": "application/json"},
        )
        assert r_nan_order.status_code == 422

        # Deterministic backtest
        bt_payload = {
            "strategy_id": "cn_daily_price_momentum",
            "symbols": ["000858", "601318"],
            "start_date": "2025-04-24",
            "end_date": "2025-05-15",
            "initial_capital": 100000.0,
        }
        bt1 = client.post("/api/quant/backtest", json=bt_payload)
        bt2 = client.post("/api/quant/backtest", json=bt_payload)
        assert bt1.status_code == 200 and bt2.status_code == 200
        assert bt1.json()["reproducibility_hash"] == bt2.json()["reproducibility_hash"]
        assert len(bt1.json()["equity_curve"]) > 0

        # Error mapping: unknown strategy -> 404, invalid capital/symbols -> 422
        assert (
            client.post(
                "/api/quant/backtest",
                json={**bt_payload, "strategy_id": "missing_strat_xyz"},
            ).status_code
            == 404
        )
        assert (
            client.post(
                "/api/quant/backtest",
                json={**bt_payload, "initial_capital": -100.0},
            ).status_code
            == 422
        )
        assert (
            client.post(
                "/api/quant/backtest",
                json={**bt_payload, "symbols": []},
            ).status_code
            == 422
        )

        # Multi-strategy comparison
        r_cmp = client.post(
            "/api/quant/compare",
            json={
                "strategy_ids": ["value_quality_margin_of_safety", "m4_test_mom"],
                "symbols": ["000858", "601318"],
                "start_date": "2025-04-24",
                "end_date": "2025-05-15",
            },
        )
        assert r_cmp.status_code == 200
        cmp_data = r_cmp.json()
        assert len(cmp_data["results"]) == 2
        assert set(cmp_data["results"].keys()) == {
            "value_quality_margin_of_safety",
            "m4_test_mom",
        }
        assert len(cmp_data["aligned_equity_curves"]) > 0
        assert "value_quality_margin_of_safety" in cmp_data["aligned_equity_curves"][0]
        assert "m4_test_mom" in cmp_data["aligned_equity_curves"][0]

        # Portfolio risk (explicit price_history & DB-backed price_history=None)
        r_risk1 = client.post(
            "/api/quant/portfolio-risk",
            json={
                "holdings": [
                    {"symbol": "000858", "weight": 0.5, "sector": "消费"},
                    {"symbol": "601318", "weight": 0.5, "sector": "金融"},
                ],
                "price_history": {
                    "000858": [129.0, 130.0, 130.85, 131.5],
                    "601318": [50.0, 50.5, 51.2, 50.9],
                },
            },
        )
        assert r_risk1.status_code == 200
        assert r_risk1.json()["hhi"] == pytest.approx(0.5, abs=0.02)

        r_risk2 = client.post(
            "/api/quant/portfolio-risk",
            json={
                "holdings": [
                    {"symbol": "000858", "weight": 0.6},
                    {"symbol": "601318", "weight": 0.4},
                ],
            },
        )
        assert r_risk2.status_code == 200
        assert r_risk2.json()["hhi"] == pytest.approx(0.52, abs=0.02)

        # Invalid holding weight -> 422; empty holdings=[] preserves warning behavior (200)
        assert (
            client.post(
                "/api/quant/portfolio-risk",
                json={"holdings": [{"symbol": "000858", "weight": "bad"}]},
            ).status_code
            == 422
        )
        r_risk_empty = client.post("/api/quant/portfolio-risk", json={"holdings": []})
        assert r_risk_empty.status_code == 200
        assert "empty_or_zero_portfolio" in r_risk_empty.json().get("warnings", [])


def test_baseline_seeded_even_when_dynamic_bars_exist(
    isolated_api_env: dict[str, Path],
) -> None:
    """Pre-existing dynamic ingestion (e.g. CLI ask before web start) must not suppress static_baseline seeding."""
    with db_session(isolated_api_env["db_path"]) as con:
        con.execute(
            """
            INSERT INTO market_bars VALUES
            ('600900', 'CN', DATE '2026-11-26', 29.0, 29.5, 28.9, 29.4, 10000, 294000, 'akshare_tx')
            """
        )

    app = create_app()
    with TestClient(app) as client:
        r_cmp = client.post(
            "/api/quant/compare",
            json={
                "strategy_ids": ["value_quality_margin_of_safety", "cn_daily_price_momentum"],
                "symbols": ["000858", "601318"],
                "start_date": "2025-04-24",
                "end_date": "2025-05-15",
                "initial_capital": 100000,
                "market": "CN",
            },
        )
        assert r_cmp.status_code == 200, r_cmp.text
        assert len(r_cmp.json()["results"]) == 2


# ---------------------------------------------------------------------------
# 4. Paper-Trading Lifecycle & Rule Enforcement
# ---------------------------------------------------------------------------


def _seed_paper_bars(db_path: Path) -> None:
    with db_session(db_path) as con:
        con.execute(
            """INSERT INTO market_bars VALUES
            ('000858', 'CN', DATE '2025-05-14', 130.11, 131.66, 129.90, 130.85, 12000, 1570200, 'akshare_tx'),
            ('000858', 'CN', DATE '2025-05-15', 132.00, 133.50, 131.00, 132.50, 12000, 1590000, 'akshare_tx')
            """
        )


def test_paper_trading_lifecycle_t1_and_validation(
    isolated_api_env: dict[str, Path],
) -> None:
    _seed_paper_bars(isolated_api_env["db_path"])
    app = create_app()
    with TestClient(app) as client:
        r_reset = client.post("/api/paper/reset", json={"initial_capital": 100000.0, "initial_date": "2025-05-14"})
        assert r_reset.status_code == 200
        d1 = r_reset.json()["current_date"]
        d2 = (date.fromisoformat(d1) + timedelta(days=1)).isoformat()

        # Missing required fields / overflow quantity -> 422
        assert client.post("/api/paper/order", json={}).status_code == 422
        assert (
            client.post(
                "/api/paper/order",
                json={"symbol": "000858", "side": "BUY", "quantity": 3_000_000_000},
            ).status_code
            == 422
        )

        # Invalid CN buy lot size (50 shares) -> rejected cleanly preserving cash
        r_bad_lot = client.post(
            "/api/paper/order",
            json={"symbol": "000858", "side": "BUY", "quantity": 50, "market": "CN"},
        )
        assert r_bad_lot.status_code == 200
        assert r_bad_lot.json()["accepted"] is False

        acc_after_rej = client.get("/api/paper/account").json()
        assert acc_after_rej["cash"] == pytest.approx(100000.0)
        assert acc_after_rej["positions"] == []

        # Valid CN buy with reference_bar=None (auto-resolved from market_bars)
        r_buy = client.post(
            "/api/paper/order",
            json={"symbol": "000858", "side": "BUY", "quantity": 100, "market": "CN", "trade_date": d1},
        )
        assert r_buy.status_code == 200
        assert r_buy.json()["accepted"] is True

        # Same-day T+1 sell rejected
        r_t1_sell = client.post(
            "/api/paper/order",
            json={"symbol": "000858", "side": "SELL", "quantity": 100, "market": "CN", "trade_date": d1},
        )
        assert r_t1_sell.status_code == 200
        assert r_t1_sell.json()["accepted"] is False

        # Advance day unlocks sellable_qty
        r_adv = client.post(
            "/api/paper/advance-day",
            json={"new_date": d2, "mark_prices": {"000858": 132.5}},
        )
        assert r_adv.status_code == 200
        assert r_adv.json()["positions"][0]["sellable_qty"] == 100

        # Next day sell succeeds with stamp duty
        r_sell = client.post(
            "/api/paper/order",
            json={
                "symbol": "000858",
                "side": "SELL",
                "quantity": 100,
                "market": "CN",
                "trade_date": d2,
                "reference_bar": {"open": 132.0, "high": 133.5, "low": 131.0, "close": 132.5, "prev_close": 130.85},
            },
        )
        assert r_sell.status_code == 200
        assert r_sell.json()["accepted"] is True
        assert r_sell.json()["stamp_duty"] > 0

        acc_final = client.get("/api/paper/account").json()
        assert len(acc_final["orders"]) >= 4
        assert len(acc_final["fills"]) == 2
        assert len(acc_final["equity_history"]) >= 2


def test_paper_dates_reject_future_sessions_and_missing_real_bars(isolated_api_env: dict[str, Path]) -> None:
    _seed_paper_bars(isolated_api_env["db_path"])
    with TestClient(create_app()) as client:
        def reset(day: str):
            return client.post("/api/paper/reset", json={"initial_date": day})

        def advance(day: str):
            return client.post("/api/paper/advance-day", json={"new_date": day, "mark_prices": {"000858": 999}})

        def buy(**overrides: Any):
            return client.post("/api/paper/order", json={"symbol": "000858", "side": "BUY", "quantity": 100, **overrides})

        assert reset("2025-05-13").status_code == 422  # Only bundled example data.
        assert reset("2025-05-14").status_code == 200
        account = client.get("/api/paper/account").json()
        future = (date.fromisoformat(account["market_today"]["CN"]) + timedelta(days=1)).isoformat()
        assert reset(future).status_code == advance(future).status_code == 422
        future_order = buy(trade_date=future).json()
        assert future_order["reject_code"] == "invalid_trade_date"
        assert buy(trade_date="2025-05-15").json()["reject_code"] == "invalid_trade_date"

        # The database supplies the account-date bar even without trade_date in the request.
        filled = buy(reference_bar={"open": 999, "close": 999}).json()
        assert filled["accepted"] and filled["reference_price"] == pytest.approx(130.11)
        assert advance("2025-05-16").status_code == 422  # Trading session with no real bar for the holding.
        weekend = advance("2025-05-17")
        assert weekend.status_code == 422 and "2025-05-19" in weekend.json()["detail"]
        assert client.get("/api/paper/account").json()["current_date"] == "2025-05-14"

        marked = advance("2025-05-15").json()
        assert marked["positions"][0]["mark_price"] == pytest.approx(132.50)
        assert marked["positions"][0]["sellable_qty"] == 100
        missing = buy(symbol="601318", order_type="limit", limit_price=100).json()
        assert missing["reject_code"] == "missing_reference_price"
        assert client.post("/api/paper/reset").json()["current_date"] == "2025-05-15"


def test_paper_skips_holidays_and_waits_for_shared_sessions(
    isolated_api_env: dict[str, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    with db_session(isolated_api_env["db_path"]) as con:
        con.execute("""INSERT INTO market_bars VALUES
            ('000858', 'CN', DATE '2025-05-06', 120, 122, 119, 121, 12000, 1452000, 'akshare_tx'),
            ('000858', 'CN', DATE '2025-07-03', 125, 127, 124, 126, 12000, 1512000, 'akshare_tx'),
            ('000858', 'CN', DATE '2025-07-07', 126, 128, 125, 127, 12000, 1524000, 'akshare_tx'),
            ('AAPL', 'US', DATE '2025-07-03', 200, 202, 199, 201, 12000, 2412000, 'yfinance'),
            ('AAPL', 'US', DATE '2025-07-07', 201, 203, 200, 202, 12000, 2424000, 'yfinance')
        """)
    today = "2025-07-04"
    monkeypatch.setattr(api_module, "paper_today", lambda market: today)
    with TestClient(create_app()) as client:
        reset = client.post("/api/paper/reset", json={"initial_date": "2025-05-01"})
        assert reset.status_code == 200 and reset.json()["current_date"] == "2025-05-06"
        assert client.post("/api/paper/reset", json={"initial_date": "2025-07-03"}).status_code == 200
        for symbol, market, quantity in (("000858", "CN", 100), ("AAPL", "US", 1)):
            order = client.post("/api/paper/order", json={"symbol": symbol, "market": market, "side": "BUY", "quantity": quantity})
            assert order.status_code == 200 and order.json()["accepted"]

        def advance():
            return client.post("/api/paper/advance-day", json={"new_date": "2025-07-04"})

        assert advance().status_code == 422
        account = client.get("/api/paper/account").json()
        assert account["current_date"] == "2025-07-03"
        assert account["next_trade_dates"] == {"CN": None, "US": None}
        def calendar(purpose: str, month: str = "2025-07-01") -> list[str]:
            response = client.get("/api/paper/trading-dates", params={"month": month, "market": "CN", "purpose": purpose})
            assert response.status_code == 200, response.text
            return response.json()["dates"]

        assert "2025-07-04" in calendar("reset")
        assert "2025-05-01" not in calendar("reset", "2025-05-01")
        assert calendar("advance") == []

        today = "2025-07-07"
        assert client.get("/api/paper/account").json()["next_trade_dates"] == {"CN": today, "US": today}
        assert calendar("advance") == [today]
        advanced = advance()
        assert advanced.status_code == 200, advanced.text
        assert advanced.json()["current_date"] == today
        assert {position["symbol"]: position["mark_price"] for position in advanced.json()["positions"]} == {
            "000858": 127, "AAPL": 202,
        }


def test_paper_fee_settings_persist_and_apply_to_new_fills(isolated_api_env: dict[str, Path]) -> None:
    _seed_paper_bars(isolated_api_env["db_path"])
    with db_session(isolated_api_env["db_path"]) as con:
        con.execute("""INSERT INTO market_bars VALUES
            ('AAPL', 'US', DATE '2025-05-15', 200, 202, 199, 201, 12000, 2412000, 'yfinance')
        """)
    with TestClient(create_app()) as client:
        assert client.post("/api/paper/reset", json={"initial_date": "2025-05-14"}).status_code == 200
        order = {"symbol": "000858", "side": "BUY", "quantity": 100}
        original = client.post("/api/paper/order", json=order).json()
        assert original["accepted"] and original["commission"] == 5
        updates = {
            "cn_min_commission": 12, "cn_transfer_rate": 0.001, "cn_stamp_duty_rate": 0.002, "slippage_bps": 0,
            "us_commission_rate": 0.001, "us_per_share_fee": 0.10, "us_min_commission": 0.50,
        }
        saved = client.patch("/api/paper/fees", json=updates)
        assert saved.status_code == 200, saved.text
        assert saved.json()["cn_commission_rate"] == 0.0003
        for invalid in ({"cn_min_commission": -1}, {"cn_transfer_rate": True}, {"slippage_bps": 10000}, {"unknown": 1}):
            assert client.patch("/api/paper/fees", json=invalid).status_code == 422

        account = client.get("/api/paper/account").json()
        assert account["fee_settings"] == saved.json()
        assert account["fills"][0]["commission"] == 5
        assert client.post("/api/paper/advance-day", json={"new_date": "2025-05-15"}).status_code == 200
        sale = client.post("/api/paper/order", json={**order, "side": "SELL"}).json()
        assert sale["accepted"] and sale["fill_price"] == sale["reference_price"] == 132
        assert (sale["commission"], sale["transfer_fee"], sale["stamp_duty"]) == (12, 13.20, 26.40)
        us_fill = client.post("/api/paper/order", json={"symbol": "AAPL", "market": "US", "side": "BUY", "quantity": 3}).json()
        assert us_fill["accepted"] and us_fill["commission"] == 0.90
        reset = client.post("/api/paper/reset").json()
        assert reset["fee_settings"] == saved.json()


# ---------------------------------------------------------------------------
# 5. Agent Query & SSE Stream
# ---------------------------------------------------------------------------


def test_agent_query_and_sse_stream_events_and_errors(
    isolated_api_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    received_options = []

    def _fake_run(
        prompt: str,
        mode: str = "auto",
        session_id: str | None = None,
        on_event: Any = None,
        timeout_seconds: float = 300.0,
        **overrides: str,
    ) -> dict[str, Any]:
        received_options.append(overrides)
        if on_event is not None:
            on_event({"type": "status", "stage": "started", "prompt": prompt, "mode": mode})
            on_event({"type": "tool_start", "tool_call_id": "tc1", "name": "query_stored_market_data", "args": {"symbol": "000858"}})
            on_event({"type": "tool_end", "tool_call_id": "tc1", "name": "query_stored_market_data", "args": {"symbol": "000858"}, "result_summary": "15 bars", "duration_ms": 12, "is_error": False})
            on_event({"type": "verification", "grounded": True, "passed": True, "ungrounded_numbers": [], "warnings": []})
            on_event({"type": "final_answer", "answer": "000858 五粮液近期收盘约 130.85 元，来源 market_bars。", "sources": ["duckdb:market_bars"], "duration_ms": 25})
        return {
            "prompt": prompt,
            "tool_calls": [
                {
                    "tool_call_id": "tc1",
                    "name": "query_stored_market_data",
                    "args": {"symbol": "000858"},
                    "result_summary": "15 bars",
                    "duration_ms": 12,
                }
            ],
            "verification": {"grounded": True, "passed": True, "ungrounded_numbers": []},
            "answer": "000858 五粮液近期收盘约 130.85 元，来源 market_bars。",
            "sources": ["duckdb:market_bars"],
            "duration_ms": 25,
        }

    monkeypatch.setattr(api_module, "run_research_query", _fake_run)
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "https://default.example/v1")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-server-secret")
    monkeypatch.setenv("DEEPSEEK_MODEL", "default-model")

    app = create_app()
    with TestClient(app) as client:
        assert client.get("/api/agent/settings").json() == {
            "base_url": "https://default.example/v1", "has_api_key": True, "model": "default-model",
        }
        # Empty prompts -> 422
        assert client.post("/api/agent/query", json={"prompt": "   "}).status_code == 422
        assert client.post("/api/agent/query", json={}).status_code == 422
        assert client.get("/api/agent/stream", params={"prompt": "   "}).status_code == 422

        # Valid POST query
        r_q = client.post("/api/agent/query", json={"prompt": "分析000858", "model": "   "})
        assert r_q.status_code == 200
        q_json = r_q.json()
        assert len(q_json["tool_calls"]) == 1
        assert "000858" in q_json["answer"]

        # Valid GET SSE stream
        r_sse = client.get("/api/agent/stream", params={"prompt": "分析000858"})
        assert r_sse.status_code == 200
        assert "text/event-stream" in r_sse.headers.get("content-type", "")
        parsed = _parse_sse_events(r_sse.text)
        ev_names = [name for name, _ in parsed]
        assert ev_names == ["status", "tool_start", "tool_end", "verification", "final_answer"]
        assert parsed[-1][1]["sources"] == ["duckdb:market_bars"]
        assert received_options == [{}, {}]

        overrides = {"base_url": "https://custom.example/v1", "api_key": "test-request-secret", "model": "vendor/custom-model"}
        for path in ("/api/agent/stream", "/api/agent/query"):
            response = client.post(path, json={"prompt": "分析000858", **overrides})
            assert response.status_code == 200
            assert "test-request-secret" not in response.text
            assert received_options[-1] == overrides
            if path.endswith("stream"):
                assert _parse_sse_events(response.text)[-1][0] == "final_answer"
        invalid = client.post("/api/agent/stream", json={"prompt": "test", "api_key": ["test-request-secret"]})
        assert invalid.status_code == 422
        assert "test-request-secret" not in invalid.text

        # Error mappings: RuntimeError -> 503, TimeoutError -> 504
        def _raise_runtime(*args: Any, **kwargs: Any) -> dict[str, Any]:
            raise RuntimeError("DEEPSEEK_API_KEY is missing")

        monkeypatch.setattr(api_module, "run_research_query", _raise_runtime)
        r_503 = client.post("/api/agent/query", json={"prompt": "test"})
        assert r_503.status_code == 503
        assert "DEEPSEEK_API_KEY" in r_503.json()["detail"]

        r_sse_err = client.get("/api/agent/stream", params={"prompt": "test"})
        assert r_sse_err.status_code == 200
        err_events = _parse_sse_events(r_sse_err.text)
        assert err_events[-1][0] == "error"
        assert "DEEPSEEK_API_KEY" in err_events[-1][1]["detail"]

        def _raise_timeout(*args: Any, **kwargs: Any) -> dict[str, Any]:
            raise TimeoutError("Pi agent timed out")

        monkeypatch.setattr(api_module, "run_research_query", _raise_timeout)
        assert client.post("/api/agent/query", json={"prompt": "test"}).status_code == 504


# ---------------------------------------------------------------------------
# 6. Concurrent DuckDB Access Stress Check
# ---------------------------------------------------------------------------


def test_concurrent_requests_no_duckdb_lock_conflict(
    isolated_api_env: dict[str, Path],
) -> None:
    app = create_app()
    with TestClient(app) as client:
        def _hit(idx: int) -> int:
            choice = idx % 4
            if choice == 0:
                return client.get("/api/market/bars", params={"symbol": "000858", "market": "CN"}).status_code
            if choice == 1:
                return client.get("/api/quant/strategies").status_code
            if choice == 2:
                return client.post(
                    "/api/quant/backtest",
                    json={
                        "strategy_id": "cn_daily_price_momentum",
                        "symbols": ["000858", "601318"],
                        "start_date": "2025-04-24",
                        "end_date": "2025-05-15",
                    },
                ).status_code
            return client.get("/api/paper/account").status_code

        with ThreadPoolExecutor(max_workers=8) as pool:
            codes = list(pool.map(_hit, range(24)))
        assert all(code == 200 for code in codes), codes


# ---------------------------------------------------------------------------
# 7. Headless Chromium Playwright End-to-End UI Verification
# ---------------------------------------------------------------------------


def test_playwright_ui_all_views_validation_sse_and_reload_persistence(
    isolated_api_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dist_index = Path(__file__).resolve().parents[1] / "web" / "dist" / "index.html"
    assert dist_index.is_file(), f"Built frontend missing at {dist_index}"
    _seed_paper_bars(isolated_api_env["db_path"])

    def _fake_agent(
        prompt: str,
        mode: str = "auto",
        session_id: str | None = None,
        on_event: Any = None,
        timeout_seconds: float = 300.0,
        **overrides: str,
    ) -> dict[str, Any]:
        assert overrides == {"base_url": "https://custom.example/v1", "api_key": "test-browser-key", "model": "vendor/custom-model"}
        if on_event is not None:
            on_event({"type": "status", "stage": "started", "prompt": prompt})
            on_event({"type": "tool_start", "tool_call_id": "pw1", "name": "query_stored_market_data", "args": {"sector": "电力"}})
            on_event({"type": "tool_end", "tool_call_id": "pw1", "name": "query_stored_market_data", "args": {"sector": "电力"}, "result_summary": "电力板块数据就绪", "duration_ms": 10, "is_error": False})
            on_event({"type": "verification", "grounded": True, "passed": True, "ungrounded_numbers": []})
            md_answer = (
                f"## 「{prompt}」核验分析\n\n"
                "**电力板块**近期走势稳健，核心标的如下：\n\n"
                "| 标的 | 说明 |\n|---|---|\n| 600900 | 长江电力 |\n"
            )
            on_event({"type": "final_answer", "answer": md_answer, "sources": ["duckdb:market_bars"], "duration_ms": 18})
        return {
            "prompt": prompt,
            "tool_calls": [{"tool_call_id": "pw1", "name": "query_stored_market_data", "args": {"sector": "电力"}, "result_summary": "电力板块数据就绪", "duration_ms": 10}],
            "verification": {"grounded": True, "passed": True},
            "answer": (
                f"## 「{prompt}」核验分析\n\n"
                "**电力板块**近期走势稳健，核心标的如下：\n\n"
                "| 标的 | 说明 |\n|---|---|\n| 600900 | 长江电力 |\n"
            ),
            "sources": ["duckdb:market_bars"],
            "duration_ms": 18,
        }

    monkeypatch.setattr(api_module, "run_research_query", _fake_agent)
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "https://default.example/v1")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-server-secret")
    monkeypatch.setenv("DEEPSEEK_MODEL", "default-model")

    port = _free_port()
    app = create_app()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    base_url = f"http://127.0.0.1:{port}"
    deadline = time.time() + 15.0
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"{base_url}/api/health", timeout=1.0) as resp:
                if resp.status == 200:
                    break
        except Exception:
            time.sleep(0.1)
    else:
        server.should_exit = True
        raise RuntimeError("Live test uvicorn server failed to start")

    short_tmp = Path(tempfile.mkdtemp(prefix="jevdb-pw-"))
    driver_script = r"""
import json, sys
from playwright.sync_api import sync_playwright

cfg = json.loads(sys.stdin.read())
base_url = cfg["base_url"]
console_errors, page_errors, server_errors, agent_reqs = [], [], [], []

with sync_playwright() as p:
    browser = p.chromium.launch(
        executable_path=cfg["chromium"],
        headless=True,
        args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"],
    )
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
    page.on("pageerror", lambda e: page_errors.append(str(e)))
    page.on("response", lambda r: server_errors.append({"url": r.url, "status": r.status}) if r.status >= 500 else None)
    page.on("request", lambda r: agent_reqs.append(r.url) if r.method == "POST" and "/api/agent/" in r.url else None)

    page.goto(base_url + "/", wait_until="networkidle", timeout=20000)
    page.locator("[data-tab='market'][aria-current='page']").wait_for()
    page.locator("#section-market").wait_for(state="visible")
    assert page.url == base_url + "/"
    page.locator("[data-tab='agent']").click()
    page.locator("[data-testid='agent-input']").wait_for(state="visible", timeout=15000)
    backend = page.get_by_test_id("agent-backend")
    page.wait_for_function("document.querySelector('[data-testid=agent-backend]').placeholder === 'https://default.example/v1'")
    api_key = page.get_by_test_id("agent-api-key")
    model = page.get_by_test_id("agent-model")
    assert backend.get_attribute("placeholder") == "https://default.example/v1"
    assert model.get_attribute("placeholder") == "default-model"
    assert api_key.get_attribute("placeholder") == "使用服务端已配置的 API Key"
    assert api_key.get_attribute("type") == "password"
    assert backend.input_value() == api_key.input_value() == model.input_value() == ""

    # 1. Inspect each page independently and check chart canvas dimensions.
    selectors = [
        "[data-testid='agent-input']",
        "[data-testid='agent-submit']",
        "[data-testid='tool-calls-panel']",
        "[data-testid='agent-answer']",
        "[data-testid='market-chart']",
        "[data-testid='backtest-chart']",
        "[data-testid='paper-holdings']",
        "[data-testid='paper-pnl-chart']",
    ]
    views = {}
    for s in selectors:
        tab = {
            "[data-testid='market-chart']": "market",
            "[data-testid='backtest-chart']": "quant",
            "[data-testid='paper-holdings']": "paper",
        }.get(s)
        if tab:
            page.locator(f"[data-tab='{tab}']").click()
            page.locator(s).wait_for(state="visible")
            assert page.locator("main > section:visible").count() == 1
        loc = page.locator(s).first
        if s == "[data-testid='tool-calls-panel']":
            assert not loc.is_visible()
            page.locator(".trace-disclosure > summary").click()
        box = loc.bounding_box()
        chart_rect = page.evaluate(
            "(sel) => { const r = document.querySelector(sel); const c = r && r.querySelector('canvas, svg'); if (!c) return null; const rc = c.getBoundingClientRect(); return {width: rc.width, height: rc.height}; }",
            s,
        )
        views[s] = {"visible": loc.is_visible(), "box": box, "chart": chart_rect}

    # 2. Empty prompt validation MUST block /api/agent/* requests
    page.locator("[data-tab='agent']").click()
    page.locator("[data-testid='agent-input']").fill("   ")
    page.locator("[data-testid='agent-submit']").click()
    val_text = page.locator("[data-testid='agent-validation']").inner_text().strip()
    reqs_after_empty = list(agent_reqs)

    # 3. Real SSE research query flow in UI
    page.locator(".connection-disclosure > summary").click()
    backend.fill("https://custom.example/v1")
    api_key.fill("test-browser-key")
    model.fill("vendor/custom-model")
    page.locator("[data-testid='agent-input']").fill("最近3天电力行业")
    page.locator("[data-testid='agent-submit']").click()
    page.wait_for_function(
        "() => { const el = document.querySelector('[data-testid=\"tool-calls-panel\"]'); return el && !['等待调用工具...', '正在执行工具链...'].includes(el.innerText.trim()); }",
        timeout=15000,
    )
    page.wait_for_function(
        "() => { const el = document.querySelector('[data-testid=\"agent-answer\"]'); return el && !['提交研究问题后，结论和证据会显示在这里。', '正在核验结果...'].includes(el.innerText.trim()); }",
        timeout=15000,
    )
    tool_text = page.locator("[data-testid='tool-calls-panel']").inner_text().strip()
    answer_text = page.locator("[data-testid='agent-answer']").inner_text().strip()
    answer_md_tags = page.evaluate(
        "() => ({ h2: document.querySelectorAll('[data-testid=\"agent-answer\"] h2').length, strong: document.querySelectorAll('[data-testid=\"agent-answer\"] strong').length, table: document.querySelectorAll('[data-testid=\"agent-answer\"] table').length })"
    )

    # 4. Reload and confirm the last submitted connection and paper holdings persist.
    saved = page.evaluate("JSON.parse(localStorage.getItem('jevdb.agent.lastConnection'))")
    assert saved == {"base_url": "https://custom.example/v1", "model": "vendor/custom-model"}
    backend.fill("https://unsent.example/v1")
    model.fill("unsent-model")
    page.reload(wait_until="networkidle", timeout=20000)
    page.locator(".connection-disclosure > summary").click()
    assert api_key.input_value() == ""
    assert api_key.get_attribute("placeholder") == "请输入此 Base URL 对应的 API Key"
    assert backend.input_value() == model.input_value() == ""
    assert backend.get_attribute("placeholder") == saved["base_url"]
    assert model.get_attribute("placeholder") == saved["model"]
    api_key.fill("test-browser-key")
    page.get_by_test_id("agent-input").fill("复用上次连接")
    with page.expect_request(lambda r: r.method == "POST" and "/api/agent/stream" in r.url) as pending:
        page.get_by_test_id("agent-submit").click()
    request_body = pending.value.post_data_json
    assert {key: request_body[key] for key in saved} == saved
    page.get_by_test_id("agent-answer").get_by_text("复用上次连接", exact=False).wait_for()
    page.locator("[data-tab=paper]").click()
    page.wait_for_url("**/#paper")
    page.reload(wait_until="networkidle", timeout=20000)
    page.wait_for_function(
        "() => { const el = document.querySelector('[data-testid=\"paper-holdings\"]'); return el && el.innerText.trim().includes('000858'); }",
        timeout=15000,
    )
    holdings_text = page.locator("[data-testid='paper-holdings']").inner_text().strip()

    browser.close()

print(json.dumps({
    "views": views,
    "val_text": val_text,
    "reqs_after_empty": reqs_after_empty,
    "tool_text": tool_text,
    "answer_text": answer_text,
    "answer_md_tags": answer_md_tags,
    "holdings_text": holdings_text,
    "console_errors": console_errors,
    "page_errors": page_errors,
    "server_errors": server_errors,
}, ensure_ascii=False))
"""
    try:
        # Seed a paper order via HTTP before launching browser
        with urllib.request.urlopen(
            urllib.request.Request(
                f"{base_url}/api/paper/reset",
                data=json.dumps({"initial_capital": 100000.0}).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
        ) as r:
            d1 = json.loads(r.read().decode())["current_date"]

        with urllib.request.urlopen(
            urllib.request.Request(
                f"{base_url}/api/paper/order",
                data=json.dumps(
                    {
                        "symbol": "000858",
                        "side": "BUY",
                        "quantity": 100,
                        "market": "CN",
                        "trade_date": d1,
                        "reference_bar": {
                            "open": 130.11,
                            "high": 131.66,
                            "low": 129.90,
                            "close": 130.85,
                            "prev_close": 129.05,
                        },
                    }
                ).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
        ) as r:
            assert json.loads(r.read().decode())["accepted"] is True

        env = os.environ.copy()
        env["TMPDIR"] = str(short_tmp)
        proc = subprocess.run(
            [sys.executable, "-c", driver_script],
            input=json.dumps({"base_url": base_url, "chromium": CHROMIUM_BIN}),
            text=True,
            capture_output=True,
            env=env,
            timeout=60,
            check=False,
        )
        assert proc.returncode == 0, f"Playwright driver failed:\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}"
        out = json.loads(proc.stdout)

        assert out["console_errors"] == []
        assert out["page_errors"] == []
        assert out["server_errors"] == []
        for sel, info in out["views"].items():
            assert info["visible"] is True, f"{sel} not visible"
        for chart_sel in (
            "[data-testid='market-chart']",
            "[data-testid='backtest-chart']",
            "[data-testid='paper-pnl-chart']",
        ):
            chart = out["views"][chart_sel]["chart"]
            assert chart is not None and chart["width"] > 0 and chart["height"] > 0

        assert out["val_text"]
        assert out["reqs_after_empty"] == []
        assert "query_stored_market_data" in out["tool_text"]
        assert "电力" in out["answer_text"]
        assert "##" not in out["answer_text"] and "**" not in out["answer_text"]
        assert out["answer_md_tags"]["h2"] >= 1
        assert out["answer_md_tags"]["strong"] >= 1
        assert out["answer_md_tags"]["table"] >= 1
        assert "000858" in out["holdings_text"]
    finally:
        server.should_exit = True
        thread.join(timeout=5)
        shutil.rmtree(short_tmp)


def test_playwright_paper_trading_ui_order_validation_t1_and_reload(
    isolated_api_env: dict[str, Path],
) -> None:
    dist_index = Path(__file__).resolve().parents[1] / "web" / "dist" / "index.html"
    assert dist_index.is_file(), f"Built frontend missing at {dist_index}"
    _seed_paper_bars(isolated_api_env["db_path"])
    with db_session(isolated_api_env["db_path"]) as con:
        con.execute("""INSERT INTO market_bars VALUES
            ('000858', 'CN', DATE '2025-05-16', 132, 133, 131, 132.50, 12000, 1590000, 'akshare_tx'),
            ('000858', 'CN', DATE '2025-05-19', 133, 134, 132, 133.50, 12000, 1602000, 'akshare_tx')
        """)
    PaperAccountService(isolated_api_env["ledger_path"], initial_date="2025-05-16")

    port = _free_port()
    app = create_app()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    base_url = f"http://127.0.0.1:{port}"
    deadline = time.time() + 15.0
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"{base_url}/api/health", timeout=1.0) as resp:
                if resp.status == 200:
                    break
        except Exception:
            time.sleep(0.1)
    else:
        server.should_exit = True
        raise RuntimeError("Live test uvicorn server failed to start")

    short_tmp = Path(tempfile.mkdtemp(prefix="jevdb-pw-"))
    driver_script = r"""
import json, sys
from playwright.sync_api import sync_playwright

cfg = json.loads(sys.stdin.read())
base_url = cfg["base_url"]
console_errors, page_errors, server_errors, order_reqs = [], [], [], []

with sync_playwright() as p:
    browser = p.chromium.launch(
        executable_path=cfg["chromium"],
        headless=True,
        args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"],
    )
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
    page.on("pageerror", lambda e: page_errors.append(str(e)))
    page.on("response", lambda r: server_errors.append({"url": r.url, "status": r.status}) if r.status >= 500 else None)
    page.on("request", lambda r: order_reqs.append(r.url) if "/api/paper/order" in r.url else None)

    page.goto(base_url + "/", wait_until="networkidle", timeout=20000)
    page.locator("[data-tab='paper']").click()

    paper_sec = page.locator("#section-paper")
    paper_sec.get_by_text("交易规则与费用", exact=True).click()
    min_commission = paper_sec.get_by_label("A 股最低佣金（元）")
    min_commission.fill("12")
    paper_sec.get_by_role("button", name="保存费用设置").click()
    paper_sec.get_by_text("费用设置已保存", exact=False).wait_for()
    page.reload(wait_until="networkidle")
    paper_sec.get_by_text("交易规则与费用", exact=True).click()
    assert min_commission.input_value() == "12"
    paper_sec.get_by_text("交易规则与费用", exact=True).click()
    qty_input = paper_sec.locator("input[aria-label='下单数量']")
    qty_input.wait_for(state="visible", timeout=15000)

    # 1. Default quantity 100 MUST pass HTML5 validity (no stepMismatch)
    default_validity = qty_input.evaluate(
        "el => ({value: el.value, min: el.min, step: el.step, valid: el.checkValidity(), stepMismatch: el.validity.stepMismatch})"
    )

    # 2. Odd-lot CN BUY 50 must reach handleOrder and render visible .err banner without firing /api/paper/order
    qty_input.fill("50")
    paper_sec.locator("button:has-text('提交模拟订单')").click()
    err_50 = paper_sec.locator(".err").inner_text().strip()
    reqs_after_50 = list(order_reqs)

    # 3. Valid CN BUY 100 (000858) must hit /api/paper/order, display 成交成功, and populate paper-holdings
    qty_input.fill("100")
    paper_sec.locator("button:has-text('提交模拟订单')").click()
    paper_sec.locator(".ok-banner").wait_for(state="visible", timeout=15000)
    ok_100 = paper_sec.locator(".ok-banner").inner_text().strip()
    assert "佣金 12" in ok_100
    page.wait_for_function(
        "() => { const el = document.querySelector('[data-testid=\"paper-holdings\"]'); return el && el.innerText.includes('000858'); }",
        timeout=15000,
    )
    reqs_after_100 = list(order_reqs)

    # 4. Same-day SELL 100 must be rejected by T+1 rule with 订单被规则拦截 banner
    paper_sec.locator("select[aria-label='买卖方向']").select_option("SELL")
    paper_sec.locator("button:has-text('提交模拟订单')").click()
    paper_sec.locator(".err").wait_for(state="visible", timeout=15000)
    err_t1 = paper_sec.locator(".err").inner_text().strip()

    # 5. Advance trading day and reload page to verify persistence (quantity=100, sellable_qty=100)
    advance_picker = paper_sec.get_by_role("button", name="目标交易日：2025-05-19")
    advance_button = paper_sec.get_by_role("button", name="推进下一交易日")
    advance_picker.click()
    advance_calendar = paper_sec.get_by_role("group", name="目标交易日日历")
    from playwright.sync_api import expect
    advance_calendar.get_by_role("button", name="下个月").click()
    expect(advance_calendar.get_by_label("日历月份")).to_have_value("2025-06")
    advance_calendar.get_by_role("button", name="上个月").click()
    expect(advance_calendar.get_by_label("日历月份")).to_have_value("2025-05")
    expect(advance_calendar.get_by_role("button", name="2025-05-19")).to_be_enabled()
    expect(advance_calendar.get_by_role("button", name="2025-05-17")).to_be_disabled()
    expect(advance_calendar.get_by_role("button", name="2025-05-16")).to_be_disabled()
    advance_calendar.get_by_role("button", name="2025-05-19").click()
    advance_button.click()
    paper_sec.get_by_text("交易日已推进至 2025-05-19。", exact=True).wait_for()
    page.wait_for_function(
        "() => Array.from(document.querySelectorAll('[data-testid=\"paper-holdings\"] tbody tr')).some(tr => { const c = Array.from(tr.querySelectorAll('td')).map(td => td.innerText.trim()); return c[0] === '000858' && c[2] === '100' && c[3] === '100'; })",
        timeout=15000,
    )

    page.reload(wait_until="networkidle", timeout=20000)
    page.wait_for_function(
        "() => Array.from(document.querySelectorAll('[data-testid=\"paper-holdings\"] tbody tr')).some(tr => { const c = Array.from(tr.querySelectorAll('td')).map(td => td.innerText.trim()); return c[0] === '000858' && c[2] === '100' && c[3] === '100'; })",
        timeout=15000,
    )
    persisted_row = page.evaluate(
        "() => { const tr = Array.from(document.querySelectorAll('[data-testid=\"paper-holdings\"] tbody tr')).find(r => r.querySelector('td') && r.querySelector('td').innerText.trim() === '000858'); return tr ? Array.from(tr.querySelectorAll('td')).map(td => td.innerText.trim()) : null; }"
    )
    paper_sec.get_by_role("button", name="重置账户", exact=True).click()
    reset_dialog = paper_sec.get_by_role("dialog")
    reset_dialog.get_by_role("button", name="起始交易日", exact=True).click()
    reset_calendar = reset_dialog.get_by_role("group", name="起始交易日日历")
    expect(reset_calendar.get_by_role("button", name="2025-05-16")).to_be_enabled()
    expect(reset_calendar.get_by_role("button", name="2025-05-17")).to_be_disabled()
    reset_calendar.get_by_role("button", name="2025-05-16").click()
    expect(reset_dialog.get_by_role("button", name="起始交易日：2025-05-16")).to_be_visible()
    reset_dialog.get_by_role("button", name="取消", exact=True).click()

    def limit_to_same_month(route):
        response = route.fetch()
        account = response.json()
        account["market_today"] = {"CN": "2025-05-30", "US": "2025-05-30"}
        route.fulfill(response=response, json=account)

    page.route("**/api/paper/account", limit_to_same_month)
    page.reload(wait_until="networkidle")
    paper_sec.get_by_role("button", name="目标交易日：2025-05-20").click()
    expect(advance_calendar.get_by_text("2025 年 5 月", exact=True)).to_be_visible()
    expect(advance_calendar.get_by_label("日历月份")).to_have_count(0)
    expect(paper_sec.get_by_text("可推进范围为 2025-05-20 至 2025-05-30", exact=False)).to_be_visible()

    paper_sec.get_by_role("button", name="重置账户", exact=True).click()
    reset_capital = reset_dialog.get_by_label("初始资金（元）")
    confirm_reset = reset_dialog.get_by_role("button", name="确认重置")
    expect(reset_capital).to_have_value("100000")
    for invalid_capital in ("0", "1.001"):
        reset_capital.fill(invalid_capital)
        expect(confirm_reset).to_be_disabled()
    reset_capital.fill("250000.50")
    confirm_reset.click()
    expect(paper_sec.get_by_text("初始资金为 ¥250,000.50", exact=False)).to_be_visible()
    page.reload(wait_until="networkidle")
    total_assets = paper_sec.locator(".kpi-card").filter(has_text="账户总资产")
    expect(total_assets.get_by_text("¥250,000.50", exact=True)).to_be_visible()
    cash = paper_sec.locator(".kpi-card").filter(has_text="可用现金")
    expect(cash.get_by_text("¥250,000.50", exact=True)).to_be_visible()
    paper_sec.get_by_role("button", name="重置账户", exact=True).click()
    expect(reset_capital).to_have_value("250000.5")
    reset_dialog.get_by_role("button", name="取消", exact=True).click()

    browser.close()

print(json.dumps({
    "default_validity": default_validity,
    "err_50": err_50,
    "reqs_after_50": reqs_after_50,
    "ok_100": ok_100,
    "reqs_after_100": reqs_after_100,
    "err_t1": err_t1,
    "persisted_row": persisted_row,
    "console_errors": console_errors,
    "page_errors": page_errors,
    "server_errors": server_errors,
}, ensure_ascii=False))
"""
    try:
        env = os.environ.copy()
        env["TMPDIR"] = str(short_tmp)
        proc = subprocess.run(
            [sys.executable, "-c", driver_script],
            input=json.dumps({"base_url": base_url, "chromium": CHROMIUM_BIN}),
            text=True,
            capture_output=True,
            env=env,
            timeout=60,
            check=False,
        )
        assert proc.returncode == 0, f"Playwright driver failed:\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}"
        out = json.loads(proc.stdout)

        assert out["console_errors"] == []
        assert out["page_errors"] == []
        assert out["server_errors"] == []
        assert out["default_validity"]["valid"] is True
        assert out["default_validity"]["stepMismatch"] is False
        assert "100 股" in out["err_50"]
        assert out["reqs_after_50"] == []
        assert "成交成功" in out["ok_100"]
        assert len(out["reqs_after_100"]) == 1
        assert "订单被规则拦截" in out["err_t1"]
        assert out["persisted_row"] is not None
        assert out["persisted_row"][0] == "000858"
        assert out["persisted_row"][2] == "100"
        assert out["persisted_row"][3] == "100"
    finally:
        server.should_exit = True
        thread.join(timeout=5)
        shutil.rmtree(short_tmp)


@pytest.mark.parametrize(("market", "symbols", "collector", "days"), [
    ("CN", ["600519.SH", "600036"], "ingest_a_share_stock", ["2025-06-09", "2025-06-10", "2025-06-11"]),
    ("US", ["AAPL", "MSFT"], "ingest_us_stock", ["2025-07-02", "2025-07-03"]),
])
def test_quant_short_window_fills_internal_gaps_and_discloses_skipped_symbols(
    isolated_api_env: dict[str, Path], monkeypatch: pytest.MonkeyPatch,
    market: str, symbols: list[str], collector: str, days: list[str],
) -> None:
    active = symbols[0].split(".")[0]
    skipped = symbols[1]
    calls = []

    def add_bar(symbol: str, day: str) -> None:
        with db_session(isolated_api_env["db_path"]) as con:
            con.execute("INSERT INTO market_bars VALUES (?, ?, ?, 10, 11, 9, 10, 100000, 1000000, 'test')",
                        [symbol, market, day])

    start, end = days[0], days[-1] if market == "CN" else "2025-07-04"
    missing_day = days[1]
    add_bar(active, start)
    if market == "CN":
        add_bar(active, end)

    def ingest(**kwargs: Any) -> dict[str, int]:
        assert kwargs["start_date"] == start and kwargs["end_date"] == end
        assert not kwargs["include_fundamentals"] and not kwargs["include_news"]
        symbol = kwargs["symbol"]
        calls.append(symbol)
        if symbol == active:
            add_bar(symbol, missing_day)
        else:
            add_bar(symbol, "2025-06-01")  # A provider returning warm-up only still leaves the stock unavailable.
        return {"bars": 1}

    monkeypatch.setattr(api_module, collector, ingest)
    strategy = "cn_daily_price_momentum"
    body = {"symbols": symbols, "market": market, "start_date": start, "end_date": end}
    with TestClient(create_app()) as client:
        local = client.post("/api/quant/compare", json={**body, "strategy_ids": [strategy]}).raise_for_status().json()
        assert local["symbols"] == [active]
        assert local["missing_bar_sessions"] == {active: 1}
        assert local["skipped_symbols"] == [skipped]
        assert not calls

        auto = client.post("/api/quant/backtest", json={**body, "strategy_id": strategy, "auto_fetch": True}).raise_for_status().json()
        assert [row["date"] for row in auto["equity_curve"]] == days
        assert auto["symbols"] == [active]
        assert auto["auto_fetched_symbols"] == [active]
        assert auto["skipped_symbols"] == [skipped]
        assert "missing_bar_sessions" not in auto
        assert calls == [active, skipped]
        nothing = client.post("/api/quant/backtest", json={**body, "symbols": [skipped], "strategy_id": strategy})
        assert nothing.status_code == 422 and skipped in nothing.json()["detail"]


def test_quant_custom_date_range_autofetch_and_risk_window(
    isolated_api_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ingest_calls: list[dict[str, Any]] = []

    def _fake_cn_ingest(**kwargs: Any) -> dict[str, Any]:
        ingest_calls.append(kwargs)
        sym = str(kwargs["symbol"])
        db_p = kwargs["db_path"]
        rows = [
            (sym, "CN", date(2026, 1, 5), 100.0, 102.0, 99.0, 101.0, 100000.0, 10100000.0, "akshare_tx"),
            (sym, "CN", date(2026, 1, 6), 101.0, 105.0, 100.0, 104.0, 120000.0, 12480000.0, "akshare_tx"),
            (sym, "CN", date(2026, 1, 7), 104.0, 106.0, 101.0, 102.0, 110000.0, 11220000.0, "akshare_tx"),
            (sym, "CN", date(2026, 1, 8), 102.0, 108.0, 102.0, 107.0, 150000.0, 16050000.0, "akshare_tx"),
            (sym, "CN", date(2026, 1, 9), 107.0, 110.0, 105.0, 109.0, 140000.0, 15260000.0, "akshare_tx"),
        ]
        with db_session(db_p, init=True) as con:
            con.executemany(
                """
                INSERT INTO market_bars (
                    symbol, market, trade_date, open, high, low, close, volume, amount, source
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (symbol, market, trade_date, source) DO NOTHING
                """,
                rows,
            )
        return {"status": "success", "bars": len(rows), "symbol": sym}

    monkeypatch.setattr(api_module, "ingest_a_share_stock", _fake_cn_ingest)

    app = create_app()
    with TestClient(app) as client:
        # 1. Existing static baseline window must NOT trigger network auto_fetch
        r_base = client.post(
            "/api/quant/compare",
            json={
                "strategy_ids": ["value_quality_margin_of_safety", "cn_daily_price_momentum"],
                "symbols": ["000858", "601318"],
                "start_date": "2025-04-24",
                "end_date": "2025-05-15",
                "initial_capital": 100000.0,
                "market": "CN",
                "auto_fetch": True,
            },
        )
        assert r_base.status_code == 200, r_base.text
        assert ingest_calls == []

        # 2. Missing custom window WITH auto_fetch=True fetches bars & runs backtest
        r_custom = client.post(
            "/api/quant/compare",
            json={
                "strategy_ids": ["value_quality_margin_of_safety", "cn_daily_price_momentum"],
                "symbols": ["000858", "601318"],
                "start_date": "2026-01-05",
                "end_date": "2026-01-09",
                "initial_capital": 100000.0,
                "market": "CN",
                "auto_fetch": True,
            },
        )
        assert r_custom.status_code == 200, r_custom.text
        body = r_custom.json()
        assert body["start_date"] == "2026-01-05"
        assert body["end_date"] == "2026-01-09"
        assert sorted(body.get("auto_fetched_symbols", [])) == ["000858", "601318"]
        assert len(ingest_calls) == 2
        assert all(c["start_date"] == "2026-01-05" and c["end_date"] == "2026-01-09" for c in ingest_calls)

        # 3. Portfolio risk respects explicit start_date / end_date and rejects inverted range
        r_bad = client.post(
            "/api/quant/portfolio-risk",
            json={
                "holdings": [{"symbol": "000858", "weight": 0.5}, {"symbol": "601318", "weight": 0.5}],
                "start_date": "2026-01-09",
                "end_date": "2026-01-05",
            },
        )
        assert r_bad.status_code == 422

        r_risk_2025 = client.post(
            "/api/quant/portfolio-risk",
            json={
                "holdings": [{"symbol": "000858", "weight": 0.5}, {"symbol": "601318", "weight": 0.5}],
                "start_date": "2025-04-24",
                "end_date": "2025-05-15",
            },
        )
        r_risk_2026 = client.post(
            "/api/quant/portfolio-risk",
            json={
                "holdings": [{"symbol": "000858", "weight": 0.5}, {"symbol": "601318", "weight": 0.5}],
                "start_date": "2026-01-05",
                "end_date": "2026-01-09",
            },
        )
        assert r_risk_2025.status_code == 200 and r_risk_2026.status_code == 200
        assert r_risk_2025.json()["portfolio_volatility"] != pytest.approx(
            r_risk_2026.json()["portfolio_volatility"], rel=1e-4
        )
