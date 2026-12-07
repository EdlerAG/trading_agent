import asyncio
import inspect
import logging
import os
import random
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple
import numpy as np
import orjson
import pandas as pd

from app.core.config import settings
from app.core.http_client import http_pool
from app.domain.interfaces import IService, IExchangeGateway


class MarketDataService(IService):
    """
    Високошвидкісний сервіс ринкових даних V2/V3 (QuantCore Data Coordinator):
    - Конкурентно (asyncio.gather + Semaphore) оновлює свічки по всіх 32/58 активних валютах.
    - Для CARTRIDGE_ENGINE='v3' додатково підтягує 1h дельти PremiumIndex, Spot Volume, OI та L/S
      із локальним кільцевим кешем у пам'яті (< 4 MB RAM на всі 58 монет).
    """

    __slots__ = ("_logger", "_exchange", "_last_synced_ts", "_v3_aux_cache", "_aux_cache_path", "_aux_dirty", "_unlisted_logged", "_futures_data_sem")

    def __init__(self, logger: logging.Logger, exchange_service: IExchangeGateway) -> None:
        self._logger = logger
        self._exchange = exchange_service
        self._last_synced_ts: str = ""
        self._v3_aux_cache: Dict[str, Tuple[float, Dict[int, Tuple[float, float, float, float, float, float]]]] = {}
        self._aux_cache_path = Path(settings.MARKET_CACHE_DIR) / "v3_aux_cache.json"
        self._aux_dirty: bool = False
        self._unlisted_logged: set[str] = set()
        self._futures_data_sem = asyncio.Semaphore(3)

    def _load_disk_aux_cache_sync(self) -> None:
        if not self._aux_cache_path.exists():
            return
        try:
            with open(self._aux_cache_path, "rb") as f:
                data = orjson.loads(f.read())
            if isinstance(data, dict):
                parsed = {
                    str(sym): (
                        float(entry[0]),
                        {int(k): tuple(float(x) for x in v) for k, v in entry[1].items()},
                    )
                    for sym, entry in data.items()
                    if isinstance(entry, (list, tuple)) and len(entry) == 2 and isinstance(entry[1], dict)
                }
                self._v3_aux_cache.update(parsed)
                self._logger.info(f"💾 [MarketData] Завантажено дисковий кеш V3-каналів для {len(parsed)} монет.")
        except Exception as e:
            self._logger.debug(f"[MarketData] Пропуск пошкодженого кешу V3: {e}")

    def _save_disk_aux_cache_sync(self) -> None:
        if not self._aux_dirty or not self._v3_aux_cache:
            return
        try:
            self._aux_cache_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_p = self._aux_cache_path.with_suffix(".json.tmp")
            payload = {
                sym: [float(entry[0]), {str(k): list(v) for k, v in entry[1].items()}]
                for sym, entry in self._v3_aux_cache.items()
            }
            with open(tmp_p, "wb") as f:
                f.write(orjson.dumps(payload))
            os.replace(tmp_p, self._aux_cache_path)
            self._aux_dirty = False
        except Exception as e:
            self._logger.debug(f"[MarketData] Не вдалося зберегти кеш V3: {e}")

    @property
    def name(self) -> str:
        return "MarketDataService"

    @property
    def last_synced_timestamp(self) -> str:
        return self._last_synced_ts

    async def init(self) -> None:
        from app.core.memory_guard import memory_guard
        await asyncio.to_thread(memory_guard.prune_market_cache, getattr(settings, "MAX_MARKET_CACHE_MB", 200))
        await asyncio.to_thread(self._load_disk_aux_cache_sync)

    async def shutdown(self) -> None:
        await asyncio.to_thread(self._save_disk_aux_cache_sync)

    @staticmethod
    def _bar_ts_ms(df: pd.DataFrame) -> np.ndarray:
        if "open_ms" in df.columns:
            return pd.to_numeric(df["open_ms"], errors="coerce").to_numpy(np.int64)
        if "timestamp" in df.columns:
            ts = pd.to_datetime(df["timestamp"], utc=True, errors="coerce")
            return (ts.astype("int64") // 10 ** 6).to_numpy(np.int64)
        return np.arange(len(df), dtype=np.int64) * 3_600_000

    def _apply_funding_series(
        self,
        df: pd.DataFrame,
        live_rate: float,
        history: Optional[pd.DataFrame],
    ) -> None:
        """Кожному бару — остання ставка фандінгу, відома НА ЦЕЙ бар.

        Раніше сервер писав одну й ту саму ставку в усі 1950 барів, через що
        funding_z_168 був тотожно 0, а фільтр перегріву не працював.
        Поточна ставка з fetch_funding_rates ставиться лише на останній бар.
        """
        ts = self._bar_ts_ms(df)
        if history is None or len(history) == 0 or "timestamp" not in history.columns:
            df["funding_rate"] = float(live_rate)
            df["funding_interval"] = 8.0
            return
        ev = history.dropna(subset=["timestamp", "funding_rate"])
        if len(ev) == 0:
            df["funding_rate"] = float(live_rate)
            df["funding_interval"] = 8.0
            return
        ev_ts = pd.to_numeric(ev["timestamp"], errors="coerce").to_numpy(np.int64)
        ev_rate = pd.to_numeric(ev["funding_rate"], errors="coerce").to_numpy(np.float64)
        order = np.argsort(ev_ts)
        ev_ts, ev_rate = ev_ts[order], ev_rate[order]
        # +60_000 мс захищає від ±мс джитера Binance calc_time (08:00:00.005 -> бар 08:00:00)
        pos = np.searchsorted(ev_ts, ts + 60_000, side="right") - 1
        rates = np.where(
            pos >= 0,
            ev_rate[np.clip(pos, 0, len(ev_rate) - 1)],
            0.0,
        )
        if len(rates) and np.isfinite(live_rate):
            rates[-1] = float(live_rate)
        df["funding_rate"] = rates

        # Каузальна оцінка інтервалу виплати фандінгу (4h vs 8h) з попередніх подій
        if len(ev_ts) >= 2:
            ev_dt_h = np.diff(ev_ts, prepend=ev_ts[0] - 8 * 3_600_000) / 3_600_000.0
            ev_int = np.where(ev_dt_h <= 5.0, 4.0, 8.0)
            df["funding_interval"] = np.where(
                pos >= 0,
                ev_int[np.clip(pos, 0, len(ev_int) - 1)],
                8.0,
            )
        else:
            df["funding_interval"] = 8.0

    async def _fetch_v3_aux_for_symbol(self, sym: str, target_bars: int = 240) -> Dict[int, Tuple[float, float, float, float, float, float]]:
        """Надлегке асинхронне отримання V3 каналів (premium, spot_qv, spot_tq, oi_usd, top_ls, glob_ls) із дельта-кешем."""
        import time
        now_s = time.time()
        sym_u = sym.upper()
        cached = self._v3_aux_cache.get(sym_u)
        is_warm = cached is not None and len(cached[1]) >= 180
        # Якщо вже оновлювали < 50 хв тому — повертаємо з пам'яті за 0 мс!
        if is_warm and (now_s - cached[0]) < 3000.0:
            return cached[1]

        lim_k = 8 if is_warm else min(500, max(210, target_bars))
        lim_m = 8 if is_warm else min(500, max(210, target_bars))
        spot_sym = sym_u[4:] if sym_u.startswith("1000") else sym_u
        client = http_pool.get()
        now_ms = int(now_s * 1000)

        async def _safe_json(url: str, params: Dict[str, object]) -> list:
            for attempt in range(3):
                try:
                    r = await client.get(url, params=params, timeout=7.5)
                    if r.status_code == 200:
                        d = r.json()
                        return d if isinstance(d, list) else []
                    if r.status_code in (429, 418, 500, 502, 503, 504):
                        retry_after = float(r.headers.get("Retry-After") or 0.0)
                        backoff = max(retry_after, (0.65 * (2.2 ** attempt)) + random.uniform(0.05, 0.25))
                        self._logger.warning(
                            f"⚠️ [MarketData HTTP {r.status_code}] {sym_u} backoff {backoff:.2f}s (attempt {attempt + 1}/3)"
                        )
                        await asyncio.sleep(min(backoff, 8.0))
                        continue
                    break
                except Exception:
                    if attempt < 2:
                        await asyncio.sleep(0.5 * (attempt + 1))
            return []

        async def _safe_futures_data(url: str, params: Dict[str, object]) -> list:
            async with self._futures_data_sem:
                await asyncio.sleep(random.uniform(0.05, 0.12))
                return await _safe_json(url, params)

        prem_r, spot_r, oi_r, tls_r, gls_r = await asyncio.gather(
            _safe_json("https://fapi.binance.com/fapi/v1/premiumIndexKlines", {"symbol": sym_u, "interval": "1h", "limit": lim_k}),
            _safe_json("https://api.binance.com/api/v3/klines", {"symbol": spot_sym, "interval": "1h", "limit": lim_k}),
            _safe_futures_data("https://fapi.binance.com/futures/data/openInterestHist", {"symbol": sym_u, "period": "1h", "limit": lim_m}),
            _safe_futures_data("https://fapi.binance.com/futures/data/topLongShortPositionRatio", {"symbol": sym_u, "period": "1h", "limit": lim_m}),
            _safe_futures_data("https://fapi.binance.com/futures/data/globalLongShortAccountRatio", {"symbol": sym_u, "period": "1h", "limit": lim_m}),
        )

        merged: Dict[int, List[float]] = {
            k: list(v) for k, v in (cached[1].items() if cached else {})
        }

        def _row(ts_open: int) -> List[float]:
            cur = merged.get(ts_open)
            if cur is None:
                cur = [np.nan, np.nan, np.nan, np.nan, np.nan, np.nan]
                merged[ts_open] = cur
            return cur

        for k in prem_r:
            if len(k) >= 7 and int(k[6]) < now_ms:
                _row(int(k[0]))[0] = float(k[4])
        for k in spot_r:
            if len(k) >= 11 and int(k[6]) < now_ms:
                r_l = _row(int(k[0]))
                r_l[1] = float(k[7])
                r_l[2] = float(k[10])
        for item in oi_r:
            ts_m = int(item.get("timestamp") or 0)
            if ts_m > 0 and item.get("sumOpenInterestValue") is not None:
                _row(((ts_m - 1) // 3_600_000) * 3_600_000)[3] = float(item["sumOpenInterestValue"])
        for item in tls_r:
            ts_m = int(item.get("timestamp") or 0)
            if ts_m > 0 and item.get("longShortRatio") is not None:
                _row(((ts_m - 1) // 3_600_000) * 3_600_000)[4] = float(item["longShortRatio"])
        for item in gls_r:
            ts_m = int(item.get("timestamp") or 0)
            if ts_m > 0 and item.get("longShortRatio") is not None:
                _row(((ts_m - 1) // 3_600_000) * 3_600_000)[5] = float(item["longShortRatio"])

        # Обмежуємо кільцевий буфер до останніх 540 годин (~25 КБ на монету!)
        sorted_keys = sorted(merged)[-540:]
        compact = {k: (merged[k][0], merged[k][1], merged[k][2], merged[k][3], merged[k][4], merged[k][5]) for k in sorted_keys}
        if compact:
            self._v3_aux_cache[sym_u] = (now_s, compact)
            self._aux_dirty = True
        return compact

    @classmethod
    def _inject_v3_aux_series(cls, df: pd.DataFrame, aux_map: Dict[int, Tuple[float, float, float, float, float, float]]) -> None:
        if not aux_map:
            return
        ts = cls._bar_ts_ms(df)
        n = len(ts)
        prm = np.full(n, np.nan, dtype=np.float32)
        sqv = np.full(n, np.nan, dtype=np.float32)
        stq = np.full(n, np.nan, dtype=np.float32)
        oi = np.full(n, np.nan, dtype=np.float32)
        tls = np.full(n, np.nan, dtype=np.float32)
        gls = np.full(n, np.nan, dtype=np.float32)
        last_oi = last_tl = last_gl = np.nan
        gap = 0
        for i, t_ms in enumerate(ts):
            rec = aux_map.get(int(t_ms))
            if rec is not None:
                prm[i] = rec[0]
                sqv[i] = rec[1]
                stq[i] = rec[2]
                if np.isfinite(rec[3]):
                    last_oi, gap = rec[3], 0
                else:
                    gap += 1
                if np.isfinite(rec[4]):
                    last_tl = rec[4]
                if np.isfinite(rec[5]):
                    last_gl = rec[5]
            else:
                gap += 1
            if gap <= 6:
                oi[i] = last_oi
                tls[i] = last_tl
                gls[i] = last_gl
        df["premium_close"] = prm
        df["spot_quote_volume"] = sqv
        df["spot_taker_quote"] = stq
        df["oi_usd"] = oi
        df["top_ls_ratio"] = tls
        df["global_ls_ratio"] = gls

    async def fetch_synchronized_candles(
        self,
        symbols: Tuple[str, ...],
        min_bars: int = 200,
    ) -> Dict[str, pd.DataFrame]:
        """
        Конкурентно завантажує свічки та ставки фінансування (funding rates) для всіх монет кошика.
        Записує отримане значення ставки у колонку df["funding_rate"] кожної монети для V6 Multi-Sleeve.
        """
        candles_map: Dict[str, pd.DataFrame] = {}
        sem = asyncio.Semaphore(8)

        async def _fetch_single_symbol(sym: str) -> Tuple[str, Optional[pd.DataFrame]]:
            async with sem:
                try:
                    df = await asyncio.wait_for(
                        self._exchange.fetch_delta_candles(sym, limit=settings.effective_candles_limit),
                        timeout=15.0,
                    )
                    return sym.upper(), df
                except Exception as e:
                    self._logger.warning(f"⚠️ [{sym}] Помилка завантаження свічок: {type(e).__name__}: {e!r}")
                    return sym.upper(), None

        async def _fetch_funding(syms_target: Tuple[str, ...]) -> Dict[str, float]:
            try:
                if hasattr(self._exchange, "fetch_funding_rates"):
                    return await asyncio.wait_for(
                        self._exchange.fetch_funding_rates(syms_target),
                        timeout=12.0,
                    )
                return {}
            except Exception as e:
                self._logger.warning(f"⚠️ Помилка завантаження funding rates: {type(e).__name__}: {e!r}")
                return {}

        async def _fetch_funding_history(syms_target: Tuple[str, ...]) -> Dict[str, pd.DataFrame]:
            fn = getattr(self._exchange, "fetch_funding_history", None)
            # MagicMock-заглушки в тестах не є корутинами -> тихий fallback.
            if not callable(fn) or not inspect.iscoroutinefunction(fn):
                return {}
            try:
                hist = await asyncio.wait_for(
                    fn(syms_target, hours=settings.FUNDING_HISTORY_HOURS),
                    timeout=35.0,
                )
                return hist if isinstance(hist, dict) else {}
            except Exception as e:
                self._logger.warning(f"⚠️ Помилка завантаження funding history: {type(e).__name__}: {e!r}")
                return {}

        # Відсікаємо пари, які відсутні на поточному стенді біржі (напр. ICPUSDT на Binance Demo), щоб не спамити лог щогодини!
        fn_listed = getattr(self._exchange, "is_symbol_listed", None)
        if callable(fn_listed) and not hasattr(self._exchange, "_mock_name"):
            listed_syms: List[str] = []
            newly_unlisted: List[str] = []
            for s_chk in symbols:
                res_l = fn_listed(s_chk)
                if res_l is False:
                    if s_chk.upper() not in self._unlisted_logged:
                        self._unlisted_logged.add(s_chk.upper())
                        newly_unlisted.append(s_chk.upper())
                else:
                    listed_syms.append(s_chk)
            if newly_unlisted:
                self._logger.info(
                    f"ℹ️ [MarketData] Пари відсутні на поточному стенді біржі й виключені з опитування: {', '.join(newly_unlisted)}"
                )
            eff_symbols = tuple(listed_syms)
        else:
            eff_symbols = tuple(symbols)

        # Паралельне асинхронне виконання запитів до біржі: свічки + фандінг
        t_kl0 = time.perf_counter()
        candles_task = asyncio.gather(*[_fetch_single_symbol(sym) for sym in eff_symbols])
        funding_task = _fetch_funding(eff_symbols)
        history_task = _fetch_funding_history(eff_symbols)

        candles_results, funding_map, funding_history = await asyncio.gather(
            candles_task, funding_task, history_task
        )
        klines_ms = round((time.perf_counter() - t_kl0) * 1000.0, 1)

        # Підвантаження V3 допоміжних каналів тільки коли активне ядро V3 та реальний біржовий шлюз
        t_aux0 = time.perf_counter()
        v3_aux_by_sym: Dict[str, Dict[int, Tuple[float, float, float, float, float, float]]] = {}
        is_real_gateway = getattr(self._exchange, "_exchange", None) is not None
        if settings.CARTRIDGE_ENGINE in ("v3", "v4", "v5", "v6", "qv3", "qv3_convex") and settings.ENABLE_V3_AUX_CHANNELS and is_real_gateway:
            if not self._v3_aux_cache and self._aux_cache_path.exists():
                await asyncio.to_thread(self._load_disk_aux_cache_sync)
            aux_sem = asyncio.Semaphore(4)

            async def _pull_aux(s: str):
                async with aux_sem:
                    return s.upper(), await self._fetch_v3_aux_for_symbol(s, target_bars=settings.effective_candles_limit)

            for s_k, aux_d in await asyncio.gather(*[_pull_aux(sym) for sym in eff_symbols]):
                v3_aux_by_sym[s_k] = aux_d
            if self._aux_dirty:
                await asyncio.to_thread(self._save_disk_aux_cache_sync)
        aux_ms = round((time.perf_counter() - t_aux0) * 1000.0, 1)
        self._logger.info(f"⏱️ [MarketData] klines_ms={klines_ms} | aux_ms={aux_ms} | syms={len(eff_symbols)}")

        for sym_u, df in candles_results:
            if df is not None and len(df) >= min_bars:
                fr_rate = float(funding_map.get(sym_u, 0.0))
                self._apply_funding_series(df, fr_rate, funding_history.get(sym_u))
                if sym_u in v3_aux_by_sym:
                    self._inject_v3_aux_series(df, v3_aux_by_sym[sym_u])
                candles_map[sym_u] = df
            else:
                self._logger.warning(
                    f"⚠️ [{sym_u}] Отримано недостатньо свічок ({0 if df is None else len(df)} < {min_bars})."
                )

        if "BTCUSDT" in candles_map and "timestamp" in candles_map["BTCUSDT"].columns:
            self._last_synced_ts = str(candles_map["BTCUSDT"]["timestamp"].iloc[-1])

        return candles_map
