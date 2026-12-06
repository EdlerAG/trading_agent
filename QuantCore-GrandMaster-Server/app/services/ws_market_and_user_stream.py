"""
QuantCore V6.3-B: Realtime WebSocket Market & User Data Hub (`BinanceRealtimeHub`).

Zero-blocking-I/O async hub using `websockets` + `orjson`:
  1. Futures L1 `!bookTicker` RAM cache (`O(1)` `get_bbo(symbol)`).
  2. Futures User Data Stream (`ORDER_TRADE_UPDATE` -> instant `wait_order_update(order_id, timeout_sec)`).
  3. Live Mainnet Spot+Perp `spot_perp_basis_z_60m` (`deque(maxlen=60)`, `>= 20` min warmup, `1000PEPEUSDT -> None`).
  4. Exponential backoff + proactive 23h reconnect.
"""
from __future__ import annotations

import asyncio
from collections import deque
import logging
import math
import time
from typing import Any, Deque, Dict, Optional, Tuple

import orjson
import websockets

from app.core.config import SYMBOL_SPECS, ccxt_to_symbol, settings
from app.services.smart_maker_executor import BBOQuote

DEMO_WS_BASE = "wss://fstream.binancefuture.com"
MAINNET_WS_BASE = "wss://fstream.binance.com"
MAINNET_SPOT_WS_BASE = "wss://stream.binance.com:9443"

TIER1_BASIS_SYMBOLS: Tuple[str, ...] = tuple(
    sym
    for sym, spec in SYMBOL_SPECS.items()
    if int(spec[3]) == 1 and sym != "1000PEPEUSDT"
)[:19] or (
    "BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "DOGEUSDT", "ADAUSDT",
    "AVAXUSDT", "LINKUSDT", "SUIUSDT", "NEARUSDT", "APTUSDT", "ARBUSDT",
    "OPUSDT", "INJUSDT", "AAVEUSDT", "TRXUSDT", "LTCUSDT", "TONUSDT", "UNIUSDT",
)


class BinanceRealtimeHub:
    """Async WebSocket hub for L1 bookTicker, User Data Stream, and live basis_z_60m."""

    def __init__(
        self,
        logger: Optional[logging.Logger] = None,
        exchange_service: Optional[Any] = None,
        demo_trading: Optional[bool] = None,
        basis_symbols: Tuple[str, ...] = TIER1_BASIS_SYMBOLS,
    ) -> None:
        self._logger = logger or logging.getLogger("BinanceRealtimeHub")
        self._exchange_service = exchange_service
        self._demo_trading = bool(settings.USE_DEMO_TRADING if demo_trading is None else demo_trading)
        self._basis_symbols = tuple(s.upper() for s in basis_symbols if s.upper() != "1000PEPEUSDT")

        self._bbo: Dict[str, BBOQuote] = {}
        self._order_updates: Dict[str, Dict[str, Any]] = {}
        self._order_events: Dict[str, asyncio.Event] = {}
        self._user_stream_connected: bool = False

        self._mainnet_fut_mid: Dict[str, Tuple[float, float]] = {}
        self._mainnet_spot_mid: Dict[str, Tuple[float, float]] = {}
        self._basis_hist: Dict[str, Deque[float]] = {
            s: deque(maxlen=60) for s in self._basis_symbols
        }
        self._stop_event = asyncio.Event()
        self._tasks: list[asyncio.Task[None]] = []

    @property
    def futures_ws_base(self) -> str:
        return DEMO_WS_BASE if self._demo_trading else MAINNET_WS_BASE

    @property
    def book_ticker_url(self) -> str:
        return f"{self.futures_ws_base}/ws/!bookTicker"

    def user_stream_url(self, listen_key: str) -> str:
        return f"{self.futures_ws_base}/ws/{listen_key}"

    @property
    def basis_fut_url(self) -> str:
        streams = "/".join(f"{s.lower()}@bookTicker" for s in self._basis_symbols)
        return f"{MAINNET_WS_BASE}/stream?streams={streams}"

    @property
    def basis_spot_url(self) -> str:
        streams = "/".join(f"{s.lower()}@bookTicker" for s in self._basis_symbols)
        return f"{MAINNET_SPOT_WS_BASE}/stream?streams={streams}"

    # ------------------------------------------------------------------
    # Public O(1) RAM API
    # ------------------------------------------------------------------
    def get_bbo(self, symbol: str) -> Optional[BBOQuote]:
        return self._bbo.get(ccxt_to_symbol(symbol))

    def get_basis_z_60m(self, symbol: str) -> Optional[float]:
        clean = ccxt_to_symbol(symbol)
        if clean == "1000PEPEUSDT":
            return None
        hist = self._basis_hist.get(clean)
        if not hist or len(hist) < 20:
            return None
        vals = list(hist)
        n = len(vals)
        mean = sum(vals) / n
        var = sum((x - mean) ** 2 for x in vals) / n
        std = math.sqrt(max(0.0, var))
        return (vals[-1] - mean) / max(std, 0.25)

    def get_diagnostics(self) -> Dict[str, Any]:
        return {
            "bbo_symbols": len(self._bbo),
            "user_stream_connected": self._user_stream_connected,
            "basis_ready_symbols": sum(1 for d in self._basis_hist.values() if len(d) >= 20),
        }

    # ------------------------------------------------------------------
    # Pure ingestion helpers (also used directly in unit tests)
    # ------------------------------------------------------------------
    def ingest_book_ticker_payload(self, payload: Dict[str, Any], now_ts: Optional[float] = None) -> None:
        sym = str(payload.get("s") or "").upper()
        if not sym:
            return
        bid = float(payload.get("b") or 0.0)
        ask = float(payload.get("a") or 0.0)
        if bid <= 0.0 or ask <= 0.0:
            return
        ts = float(time.time() if now_ts is None else now_ts)
        self._bbo[sym] = BBOQuote(bid=bid, ask=ask, timestamp=ts)

    def ingest_order_trade_update(self, msg: Dict[str, Any]) -> Optional[str]:
        if msg.get("e") != "ORDER_TRADE_UPDATE":
            return None
        o = msg.get("o")
        if not isinstance(o, dict):
            return None
        oid = str(o.get("i") or "")
        if not oid:
            return None
        raw_st = str(o.get("X") or "").upper()
        st_map = {
            "FILLED": "filled",
            "CANCELED": "canceled",
            "CANCELLED": "canceled",
            "EXPIRED": "expired",
            "REJECTED": "rejected",
            "NEW": "open",
            "PARTIALLY_FILLED": "open",
        }
        norm_st = st_map.get(raw_st, raw_st.lower())
        filled = float(o.get("z") or 0.0)
        avg_px = float(o.get("ap") or o.get("p") or 0.0)
        fee_cost = float(o.get("n") or 0.0)
        is_maker = bool(o.get("m", False))
        self._order_updates[oid] = {
            "id": oid,
            "status": norm_st,
            "filled": filled,
            "average": avg_px,
            "price": avg_px,
            "fee": {"cost": fee_cost},
            "is_maker": is_maker,
        }
        ev = self._order_events.get(oid)
        if ev is not None:
            ev.set()
        return oid

    async def wait_order_update(self, order_id: str, timeout_sec: float) -> Optional[Dict[str, Any]]:
        oid = str(order_id or "")
        if not oid:
            return None
        cached = self._order_updates.get(oid)
        if cached is not None and cached.get("status") in ("filled", "canceled", "expired", "rejected"):
            return cached
        ev = self._order_events.get(oid)
        if ev is None:
            ev = asyncio.Event()
            self._order_events[oid] = ev
        try:
            await asyncio.wait_for(ev.wait(), timeout=max(0.01, float(timeout_sec)))
        except asyncio.TimeoutError:
            return None
        return self._order_updates.get(oid)

    def ingest_basis_tick(self, source: str, payload: Dict[str, Any], now_ts: Optional[float] = None) -> None:
        sym = str(payload.get("s") or "").upper()
        if sym not in self._basis_hist:
            return
        bid = float(payload.get("b") or 0.0)
        ask = float(payload.get("a") or 0.0)
        if bid <= 0.0 or ask <= 0.0:
            return
        mid = 0.5 * (bid + ask)
        ts = float(time.time() if now_ts is None else now_ts)
        if source == "fut":
            self._mainnet_fut_mid[sym] = (mid, ts)
        else:
            self._mainnet_spot_mid[sym] = (mid, ts)

    def sample_basis_minute(self, now_ts: Optional[float] = None) -> int:
        ts = float(time.time() if now_ts is None else now_ts)
        sampled = 0
        for sym, hist in self._basis_hist.items():
            f_pair = self._mainnet_fut_mid.get(sym)
            s_pair = self._mainnet_spot_mid.get(sym)
            if f_pair is None or s_pair is None:
                continue
            f_mid, f_ts = f_pair
            s_mid, s_ts = s_pair
            if s_mid <= 0.0 or (ts - f_ts) > 90.0 or (ts - s_ts) > 90.0:
                continue
            basis_bps = ((f_mid / s_mid) - 1.0) * 10_000.0
            hist.append(basis_bps)
            sampled += 1
        return sampled

    # ------------------------------------------------------------------
    # Background loops (23h proactive reconnect + exponential backoff)
    # ------------------------------------------------------------------
    async def loop(self) -> None:
        self._stop_event.clear()
        self._tasks = [
            asyncio.create_task(self._book_ticker_loop(), name="hub_book_ticker"),
            asyncio.create_task(self._user_data_loop(), name="hub_user_data"),
            asyncio.create_task(self._basis_stream_loop("fut", self.basis_fut_url), name="hub_basis_fut"),
            asyncio.create_task(self._basis_stream_loop("spot", self.basis_spot_url), name="hub_basis_spot"),
            asyncio.create_task(self._basis_sampler_loop(), name="hub_basis_sampler"),
        ]
        try:
            await self._stop_event.wait()
        except asyncio.CancelledError:
            pass
        finally:
            await self.shutdown()

    async def shutdown(self) -> None:
        self._stop_event.set()
        self._user_stream_connected = False
        for t in self._tasks:
            t.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()

    async def _book_ticker_loop(self) -> None:
        backoff = 1.0
        while not self._stop_event.is_set():
            started = time.monotonic()
            try:
                async with websockets.connect(
                    self.book_ticker_url, ping_interval=20, ping_timeout=10, max_queue=4096
                ) as ws:
                    backoff = 1.0
                    while not self._stop_event.is_set():
                        if (time.monotonic() - started) >= 23 * 3600:
                            break
                        raw = await asyncio.wait_for(ws.recv(), timeout=30.0)
                        msg = orjson.loads(raw)
                        if isinstance(msg, dict):
                            self.ingest_book_ticker_payload(msg)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                self._logger.debug(f"[RealtimeHub] !bookTicker reconnect ({backoff:.1f}s): {exc}")
                await asyncio.sleep(backoff)
                backoff = min(30.0, backoff * 2.0)

    def _get_ccxt_exchange(self) -> Optional[Any]:
        if self._exchange_service is None:
            return None
        ex = getattr(self._exchange_service, "_exchange", None)
        if ex is None or hasattr(ex, "_mock_name"):
            return None
        return ex

    async def _create_listen_key(self) -> Optional[str]:
        ex = self._get_ccxt_exchange()
        if ex is None or not hasattr(ex, "fapiPrivatePostListenKey"):
            return None
        try:
            res = await asyncio.to_thread(ex.fapiPrivatePostListenKey)
            if isinstance(res, dict):
                return str(res.get("listenKey") or "") or None
        except Exception as exc:
            self._logger.debug(f"[RealtimeHub] listenKey create failed: {exc}")
        return None

    async def _keepalive_listen_key(self) -> None:
        ex = self._get_ccxt_exchange()
        if ex is None or not hasattr(ex, "fapiPrivatePutListenKey"):
            return
        try:
            await asyncio.to_thread(ex.fapiPrivatePutListenKey)
        except Exception:
            pass

    async def _user_data_loop(self) -> None:
        backoff = 2.0
        while not self._stop_event.is_set():
            if not settings.BINANCE_API_KEY:
                await asyncio.sleep(30.0)
                continue
            lk = await self._create_listen_key()
            if not lk:
                await asyncio.sleep(backoff)
                backoff = min(60.0, backoff * 2.0)
                continue
            started = time.monotonic()
            last_keepalive = started
            try:
                async with websockets.connect(
                    self.user_stream_url(lk), ping_interval=20, ping_timeout=10, max_queue=1024
                ) as ws:
                    self._user_stream_connected = True
                    backoff = 2.0
                    while not self._stop_event.is_set():
                        now_m = time.monotonic()
                        if (now_m - started) >= 23 * 3600:
                            break
                        if (now_m - last_keepalive) >= 25 * 60:
                            await self._keepalive_listen_key()
                            last_keepalive = now_m
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=30.0)
                        except asyncio.TimeoutError:
                            continue
                        msg = orjson.loads(raw)
                        if isinstance(msg, dict):
                            if msg.get("e") == "listenKeyExpired":
                                break
                            self.ingest_order_trade_update(msg)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                self._logger.debug(f"[RealtimeHub] UserDataStream reconnect ({backoff:.1f}s): {exc}")
                await asyncio.sleep(backoff)
                backoff = min(30.0, backoff * 2.0)
            finally:
                self._user_stream_connected = False

    async def _basis_stream_loop(self, source: str, url: str) -> None:
        if not self._basis_symbols:
            return
        backoff = 2.0
        while not self._stop_event.is_set():
            started = time.monotonic()
            try:
                async with websockets.connect(url, ping_interval=20, ping_timeout=10, max_queue=4096) as ws:
                    backoff = 2.0
                    while not self._stop_event.is_set():
                        if (time.monotonic() - started) >= 23 * 3600:
                            break
                        raw = await asyncio.wait_for(ws.recv(), timeout=30.0)
                        msg = orjson.loads(raw)
                        data = msg.get("data") if isinstance(msg, dict) else None
                        if isinstance(data, dict):
                            self.ingest_basis_tick(source, data)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                self._logger.debug(f"[RealtimeHub] basis-{source} reconnect ({backoff:.1f}s): {exc}")
                await asyncio.sleep(backoff)
                backoff = min(30.0, backoff * 2.0)

    async def _basis_sampler_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=60.0)
                break
            except asyncio.TimeoutError:
                self.sample_basis_minute()
