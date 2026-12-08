import json
import os
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from fastapi import APIRouter, Depends, HTTPException, Request, Query
from fastapi.responses import FileResponse, JSONResponse
from app.core.security import verify_api_access, verify_admin_access
from app.core.config import settings
from app.core.memory_guard import memory_guard

router = APIRouter(prefix="/api/v1", tags=["Telemetry & Analytics"])


def _read_heartbeat_snapshot() -> dict:
    hb_path = getattr(settings, "HEARTBEAT_FILE", "")
    if not hb_path or not os.path.exists(hb_path):
        return {"present": False}
    try:
        with open(hb_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            ts_u = float(data.get("ts_unix", 0.0) or 0.0)
            data["present"] = True
            data["age_sec"] = round(max(0.0, time.time() - ts_u), 1) if ts_u > 0 else None
            return data
    except Exception:
        pass
    return {"present": False}


def _no_store(payload: dict) -> JSONResponse:
    return JSONResponse(content=payload, headers={"Cache-Control": "no-store, max-age=0"})


def _compute_organic_equity(actual_equity: float) -> dict:
    offset = (
        float(getattr(settings, "DEMO_GLITCH_EQUITY_OFFSET_USD", 0.0) or 0.0)
        if getattr(settings, "USE_DEMO_TRADING", False)
        else 0.0
    )
    offset = max(0.0, offset)
    org_eq = round(float(actual_equity) - offset, 2)
    base_cap = 500.0
    org_pnl_pct = round(((org_eq / base_cap) - 1.0) * 100.0, 2) if base_cap > 0 else 0.0
    return {
        "organic_equity_usd": org_eq,
        "organic_pnl_pct": org_pnl_pct,
        "demo_glitch_offset_usd": round(offset, 2),
    }


def _compute_window_v2_stats(db_service: object, days: int) -> dict:
    """Обчислює точні віконні метрики виконання (fills, maker %, VWAP arrival slippage, fees) за N діб."""
    v2_meta = db_service.get_v2_analytics_summary(days=days) if hasattr(db_service, "get_v2_analytics_summary") else {}
    fills_cnt = int(v2_meta.get("orders_filled", 0) or 0)
    maker_pct = float(v2_meta.get("maker_fill_pct", 0.0) or 0.0)
    vwap_slip = float(v2_meta.get("avg_slippage_arrival_bps", 0.0) or 0.0)
    fees_usd = float(v2_meta.get("v2_fees_usdt", 0.0) or 0.0)

    # Якщо доступні сирі виконання у db_service, перераховуємо чесний VWAP за номіналом у межах вікна
    get_exec = getattr(db_service, "get_v2_recent_executions", None)
    if callable(get_exec):
        try:
            cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
            rows = get_exec(limit=500)
            win_rows = [r for r in rows if str(r.get("ts") or "") >= cutoff and str(r.get("order_status") or "") == "FILLED"]
            if win_rows:
                fills_cnt = len(win_rows)
                tot_not = 0.0
                mk_not = 0.0
                sl_w = 0.0
                sl_not = 0.0
                tot_fee = 0.0
                for r in win_rows:
                    qty = float(r.get("executed_qty") or 0.0)
                    px = float(r.get("fill_avg_px") or r.get("arrival_mid_px") or 0.0)
                    notional = qty * px
                    m_qty = float(r.get("maker_qty") or 0.0)
                    tot_fee += float(r.get("fee_usdt") or 0.0)
                    if notional > 0:
                        tot_not += notional
                        if m_qty > 0:
                            mk_not += m_qty * px
                        elif r.get("is_maker"):
                            mk_not += notional
                        slp = r.get("slippage_arrival_bps")
                        if slp is not None:
                            sl_w += float(slp) * notional
                            sl_not += notional
                if tot_not > 0:
                    maker_pct = round(mk_not / tot_not * 100.0, 2)
                if sl_not > 0:
                    vwap_slip = round(sl_w / sl_not, 2)
                fees_usd = round(tot_fee, 4)
        except Exception:
            pass

    return {
        "window_fills_count": fills_cnt,
        "window_maker_share_pct": round(maker_pct, 2),
        "window_vwap_slippage_bps": round(vwap_slip, 2),
        "window_fees_usd": round(fees_usd, 4),
    }


@router.get("/state")
async def get_terminal_state(
    request: Request,
    days: int = Query(default=7, ge=1, le=365),
    auth_role: str = Depends(verify_api_access),
):
    """Повний зріз стану сервера, всіх активів, V2/V3 телеметрії, новин та ресурсів."""
    container = getattr(request.app.state, "container", None)
    if container is None:
        return _no_store({"ok": False, "auth_role": auth_role, "error": "Container initializing"})

    st_data = container.state_service.get_full_state_dict()
    cart_meta = container.cartridge_service.get_metadata()
    online_meta = {"status": "DISABLED_BY_CONFIG", "enabled": False}
    res_meta = memory_guard.get_resource_telemetry(cart_meta["active_cartridge"])
    news_meta = {"status": "DISABLED_BY_CONFIG", "enabled": False, "headlines": []}
    arena_meta: list = []
    arena_status = "DISABLED_BY_CONFIG"
    ws_obj = getattr(container, "ws_sentinel", None)
    ws_status = (
        "OBSERVE_ONLY"
        if (ws_obj is not None and getattr(settings, "WS_SENTINEL_OBSERVE_ONLY", False))
        else ("ACTIVE" if ws_obj is not None else "DISABLED_BY_CONFIG")
    )
    v2_meta = (
        container.db_service.get_v2_analytics_summary(days=days)
        if hasattr(container.db_service, "get_v2_analytics_summary")
        else {}
    )
    win_v2 = _compute_window_v2_stats(container.db_service, days=days)
    if isinstance(v2_meta, dict):
        v2_meta["maker_fill_pct"] = win_v2["window_maker_share_pct"]
        v2_meta["avg_slippage_arrival_bps"] = win_v2["window_vwap_slippage_bps"]
        v2_meta["orders_filled"] = win_v2["window_fills_count"]
        v2_meta["window_days"] = days

    tot_eq = float((st_data.get("latest_telemetry") or {}).get("total_equity", 0.0) or 0.0)
    org_meta = _compute_organic_equity(tot_eq)

    return _no_store(
        {
            "ok": True,
            "auth_role": auth_role,
            "window_days": days,
            "demo_trading": settings.USE_DEMO_TRADING,
            "virtual_equity_cap": settings.VIRTUAL_EQUITY_CAP if settings.USE_DEMO_TRADING else 0.0,
            **org_meta,
            "cartridge_engine": settings.CARTRIDGE_ENGINE,
            "candle_timeframe": settings.CANDLE_TIMEFRAME,
            "heartbeat": _read_heartbeat_snapshot(),
            "risk_limits": {
                "daily_dd_limit_pct": round(float(getattr(settings, "DAILY_DRAWDOWN_LIMIT_PCT", 0.05)) * 100.0, 2),
                "max_total_dd_pct": round(float(getattr(settings, "MAX_TOTAL_DRAWDOWN_PCT", 0.20)) * 100.0, 2),
                "hard_gross_cap": float(getattr(settings, "MAX_GROSS_LEVERAGE_CAP", 2.25)),
                "max_spread_bps": round(float(getattr(settings, "MAX_ALLOWED_SPREAD_PCT", 0.0035)) * 10_000.0, 1),
                "neutrality_imbalance_limit": float(getattr(settings, "NEUTRALITY_IMBALANCE_LIMIT", 0.05)),
            },
            "engine": st_data,
            "cartridge": cart_meta,
            "online_learning": online_meta,
            "news": news_meta,
            "shadow_arena": arena_meta,
            "shadow_arena_status": arena_status,
            "ws_sentinel_status": ws_status,
            "v2_analytics": v2_meta,
            "resources": res_meta,
        }
    )


@router.get("/radar")
async def get_multi_asset_radar(request: Request, _: str = Depends(verify_api_access)):
    """Детальний по-валютний радар сигналів, рукавів (A/B) та факторів."""
    container = getattr(request.app.state, "container", None)
    if container is None:
        return {"ok": False, "coins": {}}

    return {
        "ok": True,
        "coins": container.state_service.get_coins_radar_list(),
        "telemetry": container.state_service.latest_telemetry,
    }


@router.get("/equity")
async def get_equity_curve(
    request: Request,
    days: int = Query(default=7, ge=1, le=365),
    _: str = Depends(verify_api_access),
):
    """Векторні ряди кривої капіталу, просадки (Drawdown) та котирувань BTC для графіків."""
    container = getattr(request.app.state, "container", None)
    if container is None:
        return _no_store({"ok": False, "series": [], "kpis": {}})

    payload = container.db_service.get_equity_series_and_kpis(days=days)
    if not isinstance(payload, dict):
        return _no_store({"ok": False, "series": [], "kpis": {}})

    kpis = dict(payload.get("kpis") or {})
    latest_eq = float(kpis.get("latest_equity", 0.0) or 0.0)
    init_eq = float(kpis.get("initial_equity", latest_eq) or latest_eq)
    win_ret_pct = float(kpis.get("total_pnl_pct", 0.0) or 0.0)
    win_pnl_usd = round(latest_eq - init_eq, 2) if init_eq > 0 else 0.0
    win_mdd_pct = float(kpis.get("max_drawdown_pct", 0.0) or 0.0)
    win_wr_pct = float(kpis.get("win_rate_pct", 0.0) or 0.0)

    win_v2 = _compute_window_v2_stats(container.db_service, days=days)
    org_meta = _compute_organic_equity(latest_eq)

    kpis.update(
        {
            "window_days": days,
            "window_return_pct": round(win_ret_pct, 2),
            "window_pnl_usd": win_pnl_usd,
            "window_max_dd_pct": round(win_mdd_pct, 2),
            "window_win_rate_pct": round(win_wr_pct, 1),
            **win_v2,
            **org_meta,
        }
    )
    if float(kpis.get("total_fees_usdt", 0.0) or 0.0) == 0.0 and win_v2["window_fees_usd"] > 0:
        kpis["total_fees_usdt"] = round(win_v2["window_fees_usd"], 2)
    payload["kpis"] = kpis
    payload["window_days"] = days
    return _no_store(payload)


@router.get("/trades")
async def get_trades_journal(
    request: Request,
    limit: int = Query(default=50, ge=1, le=500),
    symbol: str = Query(default=""),
    days: int | None = Query(default=None, ge=1, le=365),
    _: str = Depends(verify_api_access),
):
    """Журнал виконаних ордерів з фільтрацією по конкретній монеті та вікну часу."""
    container = getattr(request.app.state, "container", None)
    if container is None:
        return _no_store({"ok": False, "trades": []})

    trades = container.db_service.get_recent_trades(limit=limit, symbol=symbol)
    if days is not None:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
        trades = [t for t in trades if str(t.get("time") or "") >= cutoff]
    return _no_store({"ok": True, "window_days": days, "trades": trades})


@router.get("/v2/telemetry")
async def get_v2_testnet_telemetry(
    request: Request,
    days: int = Query(default=7, ge=1, le=365),
    limit: int = Query(default=25, ge=1, le=200),
    _: str = Depends(verify_api_access),
):
    """Зведена аналітика виконання V2 Testnet (maker %, сліпедж, фандінг, останні ордери)."""
    container = getattr(request.app.state, "container", None)
    if container is None:
        return _no_store({"ok": False})

    summary = container.db_service.get_v2_analytics_summary(days=days)
    win_v2 = _compute_window_v2_stats(container.db_service, days=days)
    if isinstance(summary, dict):
        summary["maker_fill_pct"] = win_v2["window_maker_share_pct"]
        summary["avg_slippage_arrival_bps"] = win_v2["window_vwap_slippage_bps"]
        summary["orders_filled"] = win_v2["window_fills_count"]
        summary["window_days"] = days
    executions = container.db_service.get_v2_recent_executions(limit=limit)
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    executions = [e for e in executions if str(e.get("ts") or "") >= cutoff]
    return _no_store({"ok": True, "window_days": days, "summary": summary, "executions": executions})


@router.get("/v2/export")
async def download_v2_research_bundle(
    request: Request,
    _: str = Depends(verify_admin_access),
):
    """Експортує SQLite + JSONL аудит-логи Testnet у ZIP для quant_v2/testnet_reconcile.py."""
    container = getattr(request.app.state, "container", None)
    if container is None:
        raise HTTPException(status_code=503, detail="Container initializing")

    zip_path = container.db_service.export_v2_research_zip()
    if not zip_path or not os.path.exists(zip_path):
        raise HTTPException(status_code=500, detail="Не вдалося сформувати ZIP-архів телеметрії")
    return FileResponse(
        path=zip_path,
        media_type="application/zip",
        filename=os.path.basename(zip_path),
    )


@router.get("/news")
async def get_news_intelligence(
    request: Request,
    refresh: bool = Query(default=False),
    _: str = Depends(verify_api_access),
):
    """Останні заголовки RSS/Atom, макро-сентимент та статус захисту R5 Geo-Shock."""
    container = getattr(request.app.state, "container", None)
    if container is None or getattr(container, "news_service", None) is None:
        return {"ok": False, "news": {}}
    if refresh:
        await container.news_service.fetch_market_intelligence(force_refresh=True)
    return {"ok": True, "news": container.news_service.get_cached_info()}


@router.get("/arena")
async def get_shadow_arena_leaderboard(request: Request, _: str = Depends(verify_api_access)):
    """Shadow Arena вимкнено в QuantCore V6.3-A."""
    return {"ok": False, "leaderboard": []}


@router.get("/system/preflight")
async def get_system_preflight_check(request: Request, _: str = Depends(verify_admin_access)):
    """Перевірка повної передстартової готовності сервера, ключів, One-Way Mode, BNB/BFUSD та RAM."""
    container = getattr(request.app.state, "container", None)
    if container is None or getattr(container, "exchange_service", None) is None:
        return {"ok": False}
    diag = await container.exchange_service.run_preflight_diagnostics()
    return {"ok": True, "preflight": diag}


@router.get("/logs")
async def get_recent_logs(
    lines: int = Query(default=30, ge=5, le=120),
    _: str = Depends(verify_api_access),
):
    """Повертає останні рядки системного логу trading_bot.log без завантаження всього файлу в RAM."""
    if not os.path.exists(settings.LOG_PATH):
        return {"ok": True, "lines": []}
    try:
        with open(settings.LOG_PATH, "r", encoding="utf-8", errors="replace") as f:
            tail = [ln.rstrip("\r\n") for ln in deque(f, maxlen=lines)]
        return {"ok": True, "lines": tail}
    except Exception as e:
        return {"ok": False, "error": str(e), "lines": []}
