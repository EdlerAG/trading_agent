import asyncio
import logging
from typing import Any, Optional

from app.core.config import settings
from app.core.http_client import http_pool
from app.core.events import event_bus
from app.core.memory_guard import memory_guard
from app.services.state_service import StateService
from app.services.database_service import DatabaseService
from app.services.exchange_ccxt_service import ExchangeCcxtService
from app.services.market_data_service import MarketDataService
from app.services.risk_guard_service import RiskGuardService
from app.services.execution_service import MultiAssetExecutionOrchestrator
from app.services.telegram_bot_service import TelegramBotService
from app.cartridges.cartridge_loader import CartridgeLoaderService


class _NoOpOnlineLearner:
    """Нульовий за пам'яттю адаптер при вимкненому ENABLE_ONLINE_LEARNING (0 байтів V58 ваг у RAM)."""

    name = "NoOpOnlineLearner"

    async def init(self) -> None:
        pass

    async def shutdown(self) -> None:
        pass

    def get_all_learning_states(self) -> dict:
        return {}

    def get_summary_dict(self) -> dict:
        return {"status": "DISABLED_BY_CONFIG", "enabled": False}

    def save_state(self) -> None:
        pass


class _NoOpNewsService:
    """Нульовий за пам'яттю адаптер при вимкненому ENABLE_NEWS_SENTIMENT (без RSS/Gemini у RAM)."""

    name = "NoOpNewsService"
    geo_shock_prob: float = 0.0

    async def init(self) -> None:
        pass

    async def shutdown(self) -> None:
        pass

    async def fetch_market_intelligence(self, force_refresh: bool = False) -> dict:
        _ = force_refresh
        return {"macro_sentiment": 0.0, "is_geo_shock": False, "geo_shock_prob": 0.0, "headlines": [], "coin_bias": {}}

    def get_cached_info(self) -> dict:
        return {"status": "DISABLED_BY_CONFIG", "enabled": False, "macro_sentiment": 0.0, "is_geo_shock": False, "geo_shock_prob": 0.0, "headlines": []}


class ApplicationContainer:
    """DI-Контейнер мікросервісів із лінивим завантаженням (0 зайвих модулів у RAM та 0% Idle CPU)."""

    __slots__ = (
        "logger",
        "state_service",
        "online_learner",
        "db_service",
        "cartridge_service",
        "exchange_service",
        "market_data_service",
        "currency_governor",
        "risk_guard",
        "news_service",
        "shadow_arena",
        "orchestrator",
        "telegram_bot",
        "ws_sentinel",
        "realtime_hub",
        "watchdog",
    )

    def __init__(self, logger: logging.Logger) -> None:
        self.logger = logger

        self.state_service = StateService()
        self.online_learner: Any = _NoOpOnlineLearner()

        self.db_service = DatabaseService()
        self.cartridge_service = CartridgeLoaderService(logger=logger)
        self.exchange_service = ExchangeCcxtService(logger=logger, db_service=self.db_service)
        self.market_data_service = MarketDataService(logger=logger, exchange_service=self.exchange_service)
        self.currency_governor: Optional[Any] = None

        self.risk_guard = RiskGuardService(
            logger=logger,
            state_service=self.state_service,
            db_service=self.db_service,
            exchange_service=self.exchange_service,
        )

        self.news_service: Any = _NoOpNewsService()
        self.shadow_arena: Optional[Any] = None

        self.orchestrator = MultiAssetExecutionOrchestrator(
            logger=logger,
            state_service=self.state_service,
            db_service=self.db_service,
            exchange_service=self.exchange_service,
            cartridge_service=self.cartridge_service,
            online_learner=self.online_learner,
            news_service=self.news_service,
            market_data_service=self.market_data_service,
        )
        self.orchestrator.bind_risk_guard(self.risk_guard)
        self.risk_guard.bind_orchestrator(self.orchestrator)

        self.telegram_bot = TelegramBotService(
            logger=logger,
            state_service=self.state_service,
            db_service=self.db_service,
            cartridge_service=self.cartridge_service,
            news_service=self.news_service,
            orchestrator=self.orchestrator,
        )
        self.telegram_bot.bind_extra_services(exchange_service=self.exchange_service)
        self.orchestrator.bind_telegram_sender(self.telegram_bot)

        if settings.ENABLE_WS_SENTINEL:
            from app.services.ws_sentinel_service import WebSocketSentinelService
            self.ws_sentinel: Optional[Any] = WebSocketSentinelService(
                logger=logger,
                state_service=self.state_service,
                exchange_service=self.exchange_service,
                event_bus_instance=event_bus,
                orchestrator=self.orchestrator,
            )
            self.ws_sentinel.bind_telegram_sender(self.telegram_bot)
            self.orchestrator.bind_ws_sentinel(self.ws_sentinel)
        else:
            self.ws_sentinel = None

        from app.services.ws_market_and_user_stream import BinanceRealtimeHub
        self.realtime_hub: Optional[Any] = BinanceRealtimeHub(
            logger=logger,
            exchange_service=self.exchange_service,
        )
        self.exchange_service.bind_realtime_hub(self.realtime_hub)

        self.watchdog = self.risk_guard

    async def init_all(self) -> None:
        for srv in (
            self.db_service,
            self.state_service,
            self.online_learner,
            self.cartridge_service,
            self.exchange_service,
            self.market_data_service,
            self.currency_governor,
            self.risk_guard,
            self.news_service,
            self.shadow_arena,
            self.orchestrator,
            self.telegram_bot,
            self.ws_sentinel,
        ):
            if srv is not None:
                await srv.init()
        memory_guard.trim_ram()

    async def shutdown(self) -> None:
        for srv in (
            self.ws_sentinel,
            self.realtime_hub,
            self.telegram_bot,
            self.orchestrator,
            self.shadow_arena,
            self.news_service,
            self.risk_guard,
            self.currency_governor,
            self.market_data_service,
            self.exchange_service,
            self.cartridge_service,
            self.online_learner,
            self.state_service,
            self.db_service,
        ):
            if srv is None:
                continue
            try:
                await srv.shutdown()
            except Exception:
                pass
        try:
            await asyncio.wait_for(http_pool.close(), timeout=2.5)
        except Exception:
            pass
        memory_guard.trim_ram()


async def build_application_container(
    base_dir: str,
    storage_dir: str,
    wakeup_event: asyncio.Event,
    logger: logging.Logger,
) -> ApplicationContainer:
    event_bus.bind_wakeup_event(wakeup_event)
    container = ApplicationContainer(logger=logger)
    await container.init_all()
    return container
