import asyncio
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.core.metrics_math import compute_equity_bridge_dict  # noqa: E402
from app.services.database_service import DatabaseService  # noqa: E402
from app.services.exchange_ccxt_service import ExchangeCcxtService  # noqa: E402


def test_bnb_commission_converted_to_usd_in_income_ledger() -> None:
    svc = ExchangeCcxtService.__new__(ExchangeCcxtService)

    class _FakeEx:
        def fapiPublicGetTickerPrice(self, params):
            assert params["symbol"] == "BNBUSDT"
            return {"price": "600.0"}

    svc._exchange = _FakeEx()
    row = {
        "tranId": "9001",
        "time": 1_796_800_000_000,
        "asset": "BNB",
        "income": "-0.001",
        "symbol": "BTCUSDT",
        "info": "COMMISSION",
    }
    norm = svc.normalize_income_row(row, "COMMISSION", {})
    assert norm is not None
    assert norm["income_type"] == "COMMISSION"
    assert abs(norm["income_usdt"] - (-0.60)) < 1e-9


def test_bnb_price_move_pm5pct_does_not_trigger_accounting_drift(tmp_path: Path) -> None:
    db = DatabaseService(db_path=str(tmp_path / "test_bnb.db"))
    asyncio.run(db.init())
    ts0 = "2026-12-09 00:00:00"
    with db._connect() as conn:
        conn.execute(
            "INSERT INTO v2_decisions (candle_ts, recorded_at, equity, wallet_balance, upnl) VALUES (?, ?, ?, ?, ?)",
            (ts0, ts0, 1000.0, 1000.0, 0.0),
        )
        conn.commit()

    # 1.0 BNB held at $600 -> +5% move (+$30 MTM), -5% move (-$30 MTM)
    b_up = db.compute_equity_bridge(
        actual_equity=1030.0,
        current_wallet=1030.0,
        current_upnl=0.0,
        since_ts=ts0,
        collateral_fx_reval_usd=30.0,
    )
    assert abs(b_up["accounting_diff_usd"]) < 1e-6
    assert b_up["within_tolerance"] is True

    b_dn = db.compute_equity_bridge(
        actual_equity=970.0,
        current_wallet=970.0,
        current_upnl=0.0,
        since_ts=ts0,
        collateral_fx_reval_usd=-30.0,
    )
    assert abs(b_dn["accounting_diff_usd"]) < 1e-6
    assert b_dn["within_tolerance"] is True


def test_bfusd_daily_yield_classified_and_balanced_in_equity_bridge(tmp_path: Path) -> None:
    db = DatabaseService(db_path=str(tmp_path / "test_bfusd.db"))
    asyncio.run(db.init())
    ts0 = "2026-12-09 00:00:00"
    ts_ms = int(datetime(2026, 12, 9, 0, 5, 0, tzinfo=timezone.utc).timestamp() * 1000)
    with db._connect() as conn:
        conn.execute(
            "INSERT INTO v2_decisions (candle_ts, recorded_at, equity, wallet_balance, upnl) VALUES (?, ?, ?, ?, ?)",
            (ts0, ts0, 1000.0, 1000.0, 0.0),
        )
        conn.commit()

    svc = ExchangeCcxtService.__new__(ExchangeCcxtService)
    svc._exchange = None
    norm = svc.normalize_income_row(
        {
            "tranId": "777",
            "time": ts_ms,
            "asset": "BFUSD",
            "income": "0.24",
            "symbol": "",
            "info": "BFUSD daily reward",
        },
        "TRANSFER",
        {},
    )
    assert norm is not None
    assert norm["income_type"] == "BFUSD_REWARD"
    db.record_v2_income_ledger([norm])

    bridge = db.compute_equity_bridge(
        actual_equity=1000.24,
        current_wallet=1000.24,
        current_upnl=0.0,
        since_ts=ts0,
    )
    assert abs(bridge["non_trading_yield_usd"] - 0.24) < 1e-6
    assert abs(bridge["accounting_diff_usd"]) < 1e-6
    assert bridge["within_tolerance"] is True
