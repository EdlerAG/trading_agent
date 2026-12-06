import os
import sys as _sys

# Жорстке обмеження багатопотоковості C-бібліотек та Numba для мінімального споживання RAM на 1GB VPS
os.environ.setdefault("OMP_NUM_THREADS", "1")
os.environ.setdefault("MKL_NUM_THREADS", "1")
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
os.environ.setdefault("VECLIB_MAXIMUM_THREADS", "1")
os.environ.setdefault("NUMEXPR_NUM_THREADS", "1")
if "numba" not in _sys.modules:
    os.environ.setdefault("NUMBA_NUM_THREADS", os.getenv("SERVER_NUMBA_THREADS", "2"))
os.environ.setdefault("MALLOC_TRIM_THRESHOLD_", "65536")
os.environ.setdefault("MALLOC_ARENA_MAX", "2")

import gc
import time
import ctypes
import asyncio
import logging
from logging.handlers import RotatingFileHandler
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Optional

import uvicorn
from fastapi import FastAPI, Depends, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import ORJSONResponse, HTMLResponse
from dotenv import load_dotenv

# --- БАЗОВІ ШЛЯХИ ТА СХОВИЩЕ STORAGE ---
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STORAGE_DIR = os.path.join(BASE_DIR, "storage")
CARTRIDGES_DIR = os.path.join(STORAGE_DIR, "cartridges")
BACKUPS_DIR = os.path.join(STORAGE_DIR, "backups")
V2_TELEMETRY_DIR = os.path.join(STORAGE_DIR, "v2_telemetry")

for _folder in (STORAGE_DIR, CARTRIDGES_DIR, BACKUPS_DIR, V2_TELEMETRY_DIR):
    os.makedirs(_folder, exist_ok=True)

load_dotenv(os.path.join(BASE_DIR, ".env"))

# --- НАЛАШТУВАННЯ ЛОГУВАННЯ ---
LOG_PATH = os.path.join(STORAGE_DIR, "trading_bot.log")
logger = logging.getLogger("QuantCoreServer")
logger.setLevel(logging.INFO)

if not logger.handlers:
    _fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    _fh = RotatingFileHandler(LOG_PATH, maxBytes=4 * 1024 * 1024, backupCount=2, encoding="utf-8")
    _fh.setFormatter(_fmt)
    logger.addHandler(_fh)

    _ch = logging.StreamHandler()
    _ch.setFormatter(_fmt)
    logger.addHandler(_ch)


# --- АПАРАТНИЙ КОНТРОЛЬ ОПЕРАТИВНОЇ ПАМ'ЯТІ (1GB RAM VPS SHIELD) ---
def trim_process_memory() -> float:
    """
    Виконує збір сміття Python (gc.collect) та примусово повертає вільні сторінки кучі
    назад ядру Linux через glibc malloc_trim(0). Повертає поточний RSS у МБ.
    """
    from app.core.memory_guard import memory_guard
    return memory_guard.trim_ram()


# --- ГЛОБАЛЬНІ ПОДІЇ СИНХРОНІЗАЦІЇ ---
WAKEUP_EVENT = asyncio.Event()
SHUTDOWN_EVENT = asyncio.Event()


async def _wait_until_next_candle(interval_minutes: Optional[int] = None) -> bool:
    """
    Zero-Idle CPU Hibernation:
    Процес спить із 0.00% навантаженням на CPU рівно до закриття свічки (+4 сек)
    або миттєво прокидається при отриманні сигналу WAKEUP_EVENT з Telegram / Web UI.
    Інтервал береться з settings.CANDLE_INTERVAL_MINUTES (15m для V58, 60m для V2).
    """
    rss_mb = trim_process_memory()
    now = time.time()
    from app.core.config import settings
    candle_sec = int(interval_minutes or settings.CANDLE_INTERVAL_MINUTES) * 60
    next_boundary = (int(now // candle_sec) + 1) * candle_sec + 4
    sleep_seconds = max(1.0, next_boundary - now)

    next_str = datetime.fromtimestamp(next_boundary, tz=timezone.utc).strftime("%H:%M:%S UTC")
    logger.info(f"💤 Гібернація (0% CPU | RAM: {rss_mb:.1f} MB) на {sleep_seconds:.0f}с до {next_str}...")

    try:
        await asyncio.wait_for(WAKEUP_EVENT.wait(), timeout=sleep_seconds)
        WAKEUP_EVENT.clear()
        logger.info("⚡ Миттєве пробудження ядра за командою користувача!")
        return True
    except asyncio.TimeoutError:
        return False


async def trading_engine_loop(orchestrator):
    """Головний фоновий цикл торгового оркестратора (15m свічки + реал-тайм самонавчання)."""
    logger.info("⚙️ Торговий цикл QuantCore активовано (Режим: Zero-Idle CPU Hibernation).")

    # Стартовий розрахунок одразу після запуску
    try:
        await orchestrator.run_step(force_recalc=True)
    except Exception as e:
        logger.error(f"Помилка стартового кроку оркестратора: {e}", exc_info=True)

    while not SHUTDOWN_EVENT.is_set():
        forced = await _wait_until_next_candle()
        if SHUTDOWN_EVENT.is_set():
            break
        try:
            await orchestrator.run_step(force_recalc=forced)
        except Exception as e:
            logger.error(f"Помилка ітерації свічки: {e}", exc_info=True)
            if hasattr(orchestrator, "notify_error"):
                await orchestrator.notify_error(str(e))
        finally:
            trim_process_memory()


# --- LIFESPAN-ОРКЕСТРАТОР FASTAPI ---
@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("🚀 Ініціалізація QuantCore Sovereign Server...")
    tasks = []
    orchestrator = None

    try:
        # Динамічне підключення модулів із пакета app/
        from app.services.service_registry import build_application_container
        container = await build_application_container(
            base_dir=BASE_DIR,
            storage_dir=STORAGE_DIR,
            wakeup_event=WAKEUP_EVENT,
            logger=logger
        )
        app.state.container = container
        orchestrator = container.orchestrator

        tasks.append(asyncio.create_task(trading_engine_loop(orchestrator), name="trading_loop"))
        if container.telegram_bot is not None:
            tasks.append(asyncio.create_task(container.telegram_bot.polling_loop(), name="tg_polling"))
        if container.watchdog is not None:
            tasks.append(asyncio.create_task(container.watchdog.loop(), name="risk_watchdog"))
        if hasattr(container, "ws_sentinel") and container.ws_sentinel is not None:
            tasks.append(asyncio.create_task(container.ws_sentinel.loop(), name="ws_sentinel"))
        if hasattr(container, "realtime_hub") and container.realtime_hub is not None:
            tasks.append(asyncio.create_task(container.realtime_hub.loop(), name="realtime_hub"))

        rss_now = trim_process_memory()
        logger.info(f"✅ Усі мікросервіси запущено! Поточне споживання RAM: {rss_now:.1f} MB.")
    except ImportError as imp_err:
        logger.warning(
            f"⚠️ Модулі пакета app/ ще не всі створено ({imp_err}). "
            f"Сервер працює у режимі готовності інфраструктури."
        )
        app.state.container = None
    except Exception as init_err:
        logger.critical(f"❌ Помилка під час ініціалізації контейнера сервісів: {init_err}", exc_info=True)
        app.state.container = None

    yield

    # Graceful Shutdown: коректна зупинка всіх фонових задач та атомарне збереження стану
    logger.info("🛑 Отримано сигнал зупинки. Збереження стану engine_state.json та online_learning.json...")
    SHUTDOWN_EVENT.set()
    WAKEUP_EVENT.set()

    for t in tasks:
        t.cancel()
    if tasks:
        try:
            await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=3.0)
        except Exception:
            pass

    if getattr(app.state, "container", None) is not None:
        try:
            await app.state.container.shutdown()
        except Exception as e:
            logger.error(f"Помилка при закритті контейнера: {e}")

    logger.info("✅ Сервер безпечно зупинено.")


# --- ІНІЦІАЛІЗАЦІЯ FASTAPI ЗАСТОСУНКУ (GZip для економії трафіку дашборда) ---
from app.core.config import settings as _app_settings
from app.core.security import verify_admin_access

app = FastAPI(
    title="QuantCore Sovereign Multi-Asset Terminal",
    version="2.1-MultiSleeve-SOTA",
    lifespan=lifespan,
    docs_url="/docs" if _app_settings.ENABLE_API_DOCS else None,
    redoc_url="/redoc" if _app_settings.ENABLE_API_DOCS else None,
    openapi_url="/openapi.json" if _app_settings.ENABLE_API_DOCS else None,
)
app.add_middleware(GZipMiddleware, minimum_size=1000)


@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault("Permissions-Policy", "geolocation=(), microphone=(), camera=()")
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'",
    )
    return response

# Підключення маршрутів API та легкого Web-терміналу (якщо файли app/api вже створені)
try:
    from app.api.router import api_router
    app.include_router(api_router)
except ImportError:
    pass


@app.get("/health", tags=["System"])
async def health_check():
    """Ендпоінт моніторингу здоров'я та споживання оперативної пам'яті (1GB VPS)."""
    rss_mb = trim_process_memory()
    container = getattr(app.state, "container", None)
    cartridge_name = "none"
    is_paused = False

    if container is not None:
        cartridge_name = getattr(container.cartridge_service, "active_name", "loaded")
        is_paused = getattr(container.state_service, "is_paused", False)

    ws_hub_diag = None
    if container is not None and getattr(container, "realtime_hub", None) is not None:
        ws_hub_diag = container.realtime_hub.get_diagnostics()

    return {
        "status": "ok",
        "ram_rss_mb": rss_mb,
        "ram_limit_mb": int(os.getenv("RAM_LIMIT_MB", "420")),
        "active_cartridge": cartridge_name,
        "is_paused": is_paused,
        "ws_hub": ws_hub_diag,
        "timestamp_utc": datetime.now(timezone.utc).isoformat()
    }


@app.post("/api/v1/system/wakeup", tags=["System"])
async def trigger_immediate_wakeup(_: str = Depends(verify_admin_access)):
    """Миттєво будить торговий цикл для позачергового перерахунку свічки."""
    WAKEUP_EVENT.set()
    return {"ok": True, "message": "Сигнал негайного перерахунку відправлено!"}


if __name__ == "__main__":
    host = os.getenv("SERVER_HOST", "0.0.0.0")
    port = int(os.getenv("SERVER_PORT", "8501"))
    uvicorn.run(
        "main:app",
        host=host,
        port=port,
        loop="auto",
        http="auto",
        access_log=False,
        limit_concurrency=32,
        timeout_keep_alive=5,
        timeout_graceful_shutdown=5,
    )