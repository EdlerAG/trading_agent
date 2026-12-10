import asyncio
import logging
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.services.exchange_ccxt_service import ExchangeCcxtService  # noqa: E402
from app.services.execution_service import MultiAssetExecutionOrchestrator  # noqa: E402
from app.services.smart_maker_executor import BBOQuote, SmartMakerConfig, SmartMakerExecutor  # noqa: E402


def test_cancel_symbol_orders_cancels_algo_open_orders_and_captures_sl() -> None:
    svc = ExchangeCcxtService.__new__(ExchangeCcxtService)
    svc._logger = logging.getLogger("TestXRP")
    calls: list[str] = []

    class _FakeEx:
        def fetch_open_orders(self, ccxt_sym, params=None):
            return []

        def cancel_all_orders(self, ccxt_sym):
            calls.append("cancel_all_orders")

        def fapiPrivateGetOpenAlgoOrders(self, params):
            calls.append("get_algo")
            return [{"symbol": "XRPUSDT", "algoId": 123, "triggerPrice": "0.8201"}]

        def fapiPrivateDeleteAlgoOpenOrders(self, params):
            calls.append("delete_algo")
            return {"code": 200}

    svc._exchange = _FakeEx()
    ok, sl_px = svc._cancel_symbol_orders_with_sl_capture_sync("XRP/USDT:USDT", "XRPUSDT")
    assert ok is True
    assert abs(sl_px - 0.8201) < 1e-9
    assert "get_algo" in calls
    assert "delete_algo" in calls


def test_2022_retry_cancels_algo_sleeps_and_detects_already_closed() -> None:
    sleep_calls: list[float] = []
    pos_calls = 0

    class _FakeAdapter:
        async def fetch_bbo_quote(self, symbol, fallback_price: float = 0.0):
            return BBOQuote(bid=0.8063, ask=0.8068, bid_qty=100.0, ask_qty=100.0)

        def get_symbol_filters(self, symbol):
            return 0.1, 0.1, 5.0, 0.0001

        def round_price(self, symbol, px):
            return round(px, 4)

        def round_amount(self, symbol, qty):
            return round(qty, 1)

        def build_client_order_id(self, symbol, side, qty, reduce_only, bucket_tag=""):
            return f"cid_{bucket_tag}"

        async def place_post_only_limit(self, **kwargs):
            raise RuntimeError('binance {"code":-2022,"msg":"ReduceOnly Order is rejected."}')

        async def fetch_live_position_qty(self, symbol):
            nonlocal pos_calls
            pos_calls += 1
            # First check on -2022: -33.1; after cancel + 0.3s sleep: 0.0 (already closed!)
            return -33.1 if pos_calls == 1 else 0.0

        async def cancel_symbol_orders_capture_sl(self, symbol):
            return 0.8201

    async def _fake_sleep(sec):
        sleep_calls.append(sec)

    executor = SmartMakerExecutor(
        adapter=_FakeAdapter(),
        logger=logging.getLogger("Test2022"),
        sleep_fn=_fake_sleep,
    )
    res = asyncio.run(
        executor.execute_smart_maker_order(
            symbol="XRPUSDT",
            delta_qty=33.1,
            mark_price=0.8077,
            reduce_only=True,
            cfg=SmartMakerConfig(enabled=True, max_order_budget_sec=2.0, poll_interval_sec=0.5),
        )
    )
    assert res.dto is None
    assert res.telemetry.order_status == "ALREADY_CLOSED_2022"
    assert 0.3 in sleep_calls
    assert pos_calls >= 2


def test_naked_position_check_2021_cancels_and_emergency_closes() -> None:
    svc = MultiAssetExecutionOrchestrator.__new__(MultiAssetExecutionOrchestrator)
    svc._logger = logging.getLogger("TestNaked2021")
    svc._zombie_streaks = {}
    alerts_sent: list[str] = []

    async def _fake_alert(msg):
        alerts_sent.append(msg)

    svc._tg_sender = SimpleNamespace(send_alert=_fake_alert)

    coin_st = SimpleNamespace(
        current_pos_qty=-33.1,
        entry_price=0.80,
        active_sl_price=0.8201,
    )
    svc._state = SimpleNamespace(coins={"XRPUSDT": coin_st})

    actions: list[tuple] = []

    class _FakeEx:
        def get_symbol_min_qty(self, sym):
            return 0.1

        async def fetch_account_snapshot(self, syms):
            return 600.0, 0.0, {"XRPUSDT": SimpleNamespace(contracts_qty=-33.1)}, True

        async def fetch_all_open_orders_by_symbol(self, syms):
            return {"XRPUSDT": []}

        async def place_or_update_stop_loss_ex(self, sym, live_qty, sl_px):
            actions.append(("sl_ex", sym, live_qty, sl_px))
            return False, "IMMEDIATE_TRIGGER_2021"

        async def cancel_symbol_orders(self, sym):
            actions.append(("cancel", sym))
            return True

        async def execute_smart_rebalance_order(self, **kwargs):
            actions.append(("emergency", kwargs["symbol"], kwargs["delta_qty"], kwargs["reduce_only"], kwargs["note"]))
            return SimpleNamespace(avg_price=0.8250)

    svc._exchange = _FakeEx()

    cooldown_calls: list[tuple] = []

    class _FakeCartridge:
        def register_exchange_stop_hit(self, sym, pos_dir):
            cooldown_calls.append((sym, pos_dir))

    svc._cartridges = SimpleNamespace(cartridge=_FakeCartridge())

    asyncio.run(
        svc._run_post_rebalance_watchdog(
            active_syms=["XRPUSDT"],
            coin_targets_map={"XRPUSDT": -0.05},
            coin_prices={"XRPUSDT": 0.8250},
            phase_a_plans=[],
            phase_b_plans=[],
            executed_orders_summary=[],
            is_healthy_rebalance=False,
            fail_closed=False,
        )
    )

    assert ("cancel", "XRPUSDT") in actions
    assert ("emergency", "XRPUSDT", 33.1, True, "EMERGENCY_EXIT_NAKED_2021") in actions
    assert coin_st.current_pos_qty == 0.0
    assert coin_st.active_sl_price == 0.0
    assert cooldown_calls == [("XRPUSDT", -1)]
    assert len(alerts_sent) == 1
