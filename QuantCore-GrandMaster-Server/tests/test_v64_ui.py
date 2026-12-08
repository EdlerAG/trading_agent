# -*- coding: utf-8 -*-
"""Офлайн-тести для V6.4-UI: динамічний 24h/7d KPI-перерахунок, 7d дефолт, Organic Equity та fmt_price."""
from __future__ import annotations

import logging
import os
import sys
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

SERVER_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if SERVER_ROOT not in sys.path:
    sys.path.insert(0, SERVER_ROOT)

import app.api.endpoints_telemetry as ep_tel  # noqa: E402
import app.services.telegram_bot_service as tg_mod  # noqa: E402
from app.api.endpoints_telemetry import _compute_organic_equity, router as telemetry_router  # noqa: E402
from app.core.config import settings  # noqa: E402
from app.core.security import verify_api_access  # noqa: E402
from app.services.telegram_bot_service import TelegramBotService, fmt_price  # noqa: E402
from app.web.portal_html import PORTAL_HTML  # noqa: E402


class _MockDbService:
    def __init__(self) -> None:
        now = datetime.now(timezone.utc)
        self._ts_recent = (now - timedelta(hours=4)).strftime("%Y-%m-%d %H:%M:%S")
        self._ts_old = (now - timedelta(days=4)).strftime("%Y-%m-%d %H:%M:%S")

    def get_equity_series_and_kpis(self, days: int = 30):
        if days == 1:
            return {
                "ok": True,
                "series": [{"t": self._ts_recent, "eq": 606.58}],
                "kpis": {
                    "latest_equity": 606.58,
                    "initial_equity": 600.00,
                    "total_pnl_pct": 1.10,
                    "max_drawdown_pct": -0.45,
                    "win_rate_pct": 66.7,
                    "total_fees_usdt": 0.12,
                    "total_ops": 2,
                },
            }
        return {
            "ok": True,
            "series": [{"t": self._ts_old, "eq": 487.24}, {"t": self._ts_recent, "eq": 606.58}],
            "kpis": {
                "latest_equity": 606.58,
                "initial_equity": 487.24,
                "total_pnl_pct": 24.49,
                "max_drawdown_pct": -3.62,
                "win_rate_pct": 56.1,
                "total_fees_usdt": 2.91,
                "total_ops": 12,
            },
        }

    def get_v2_analytics_summary(self, days: int = 30):
        return {
            "ok": True,
            "orders_filled": 2 if days == 1 else 10,
            "maker_fill_pct": 75.0 if days == 1 else 45.0,
            "avg_slippage_arrival_bps": 2.1 if days == 1 else 4.5,
            "v2_fees_usdt": 0.12 if days == 1 else 2.50,
        }

    def get_v2_recent_executions(self, limit: int = 25):
        return [
            {
                "ts": self._ts_recent,
                "symbol": "ETHUSDT",
                "side": "BUY",
                "order_status": "FILLED",
                "executed_qty": 0.02,
                "fill_avg_px": 3000.0,
                "maker_qty": 0.02,
                "taker_qty": 0.0,
                "is_maker": 1,
                "slippage_arrival_bps": -2.0,
                "fee_usdt": 0.012,
            },
            {
                "ts": self._ts_old,
                "symbol": "SOLUSDT",
                "side": "SELL",
                "order_status": "FILLED",
                "executed_qty": 1.0,
                "fill_avg_px": 100.0,
                "maker_qty": 0.0,
                "taker_qty": 1.0,
                "is_maker": 0,
                "slippage_arrival_bps": 12.0,
                "fee_usdt": 0.050,
            },
        ]

    def get_recent_trades(self, limit: int = 50, symbol: str = ""):
        return [
            {"time": self._ts_recent, "symbol": "ETHUSDT", "side": "BUY", "amount": 0.02, "price": 3000.0, "net_pnl": 1.5},
            {"time": self._ts_old, "symbol": "SOLUSDT", "side": "SELL", "amount": 1.0, "price": 100.0, "net_pnl": -0.5},
        ]


def _make_client() -> TestClient:
    app = FastAPI()
    app.include_router(telemetry_router)
    app.dependency_overrides[verify_api_access] = lambda: "admin"
    app.state.container = SimpleNamespace(
        db_service=_MockDbService(),
        state_service=SimpleNamespace(
            get_full_state_dict=lambda: {"latest_telemetry": {"total_equity": 606.58}},
            get_coins_radar_list=lambda: [],
            latest_telemetry={"total_equity": 606.58},
        ),
        cartridge_service=SimpleNamespace(get_metadata=lambda: {"active_cartridge": "v6_multi_sleeve"}),
        ws_sentinel=None,
    )
    return TestClient(app)


def test_telemetry_24h_vs_7d_window_filtering_and_no_store_header(monkeypatch) -> None:
    monkeypatch.setattr(ep_tel, "settings", replace(settings, USE_DEMO_TRADING=True, DEMO_GLITCH_EQUITY_OFFSET_USD=103.54))
    client = _make_client()

    r_24h = client.get("/api/v1/equity?days=1")
    r_7d = client.get("/api/v1/equity?days=7")
    assert r_24h.status_code == 200 and r_7d.status_code == 200
    assert "no-store" in r_24h.headers.get("cache-control", "")

    k24 = r_24h.json()["kpis"]
    k7 = r_7d.json()["kpis"]
    assert k24["window_fills_count"] == 1
    assert k7["window_fills_count"] == 2
    assert k24["window_maker_share_pct"] == 100.0
    assert k7["window_maker_share_pct"] == 37.5
    assert k24["window_pnl_usd"] == 6.58
    assert k7["window_pnl_usd"] == 119.34
    assert k24["organic_equity_usd"] == 503.04
    assert k24["organic_pnl_pct"] == 0.61


def test_portal_html_defaults_to_7d_and_has_organic_equity_and_fmt_price() -> None:
    assert "let currentChartDays = 7;" in PORTAL_HTML
    assert 'class="seg-btn active" id="rng-7"' in PORTAL_HTML
    assert 'id="kpiOrganic"' in PORTAL_HTML
    assert "function fmtPrice(px)" in PORTAL_HTML


def test_organic_equity_applies_only_on_demo_and_ignored_on_mainnet(monkeypatch) -> None:
    monkeypatch.setattr(ep_tel, "settings", replace(settings, USE_DEMO_TRADING=True, DEMO_GLITCH_EQUITY_OFFSET_USD=103.54))
    demo_org = _compute_organic_equity(606.58)
    assert demo_org["organic_equity_usd"] == 503.04
    assert demo_org["organic_pnl_pct"] == 0.61
    assert demo_org["demo_glitch_offset_usd"] == 103.54

    monkeypatch.setattr(ep_tel, "settings", replace(settings, USE_DEMO_TRADING=False, DEMO_GLITCH_EQUITY_OFFSET_USD=103.54))
    live_org = _compute_organic_equity(606.58)
    assert live_org["organic_equity_usd"] == 606.58
    assert live_org["organic_pnl_pct"] == 21.32
    assert live_org["demo_glitch_offset_usd"] == 0.0


def test_fmt_price_and_telegram_status_organic_line(monkeypatch) -> None:
    assert fmt_price(0.00358) == "$0.00358"
    assert fmt_price(0.000412) == "$0.000412"
    assert fmt_price(0.3512) == "$0.3512"
    assert fmt_price(12.345) == "$12.345"
    assert fmt_price(46899.8) == "$46,899.80"

    monkeypatch.setattr(tg_mod, "settings", replace(settings, USE_DEMO_TRADING=True, DEMO_GLITCH_EQUITY_OFFSET_USD=103.54))
    fake_state = SimpleNamespace(
        is_paused=False,
        latest_telemetry={"total_equity": 606.58, "wallet_balance": 586.0, "unrealized_pnl": 20.58, "gross_leverage": 0.4, "net_leverage": 0.0},
        get_coins_radar_list=lambda: [{"symbol": "1000PEPEUSDT", "current_pos_qty": 0.0, "notional_usdt": 0.0, "price": 0.00358, "alpha_score": 1.2}],
    )
    bot = TelegramBotService(
        logger=logging.getLogger("test_tg"),
        state_service=fake_state,  # type: ignore[arg-type]
        db_service=_MockDbService(),  # type: ignore[arg-type]
        cartridge_service=SimpleNamespace(active_name="v6_multi_sleeve"),  # type: ignore[arg-type]
        news_service=None,
        orchestrator=None,
    )
    txt = bot._build_status_text()
    assert "$0.00358" in txt
    assert "Органічний Equity (ex-Demo glitch):" in txt
    assert "$503.04" in txt
