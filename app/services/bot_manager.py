import asyncio
import logging
from dataclasses import dataclass, field

from aiohttp import web
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.middlewares.base import BaseRequestMiddleware
from aiogram.exceptions import TelegramConflictError, TelegramUnauthorizedError
from aiogram.fsm.storage.base import DefaultKeyBuilder
from aiogram.fsm.storage.redis import RedisStorage
from aiogram.methods import GetUpdates
from redis.asyncio import Redis

from app.core.config import Settings
from app.core.crypto import decrypt_token
from app.database.repositories import (
    AppSettingsRepository,
    BotRepository,
    BotUserRepository,
    BroadcastRepository,
    MessageMapRepository,
    OwnerRepository,
)
from aiogram.types import ErrorEvent

from app.services.entitlement_service import EntitlementService
from app.services.owner_alert_service import OwnerAlertService
from app.services.relay_service import RelayService
from app.bot.child.handlers import create_child_router
from app.bot.child.middleware import ChildBotMiddleware

logger = logging.getLogger(__name__)


@dataclass
class ChildBotInstance:
    bot_id: int
    bot: Bot
    dispatcher: Dispatcher
    task: asyncio.Task | None = None
    username: str = ""


class _PollingGuardMiddleware(BaseRequestMiddleware):
    """Stops child-bot polling when token is unauthorized or persistently conflicted."""

    def __init__(self, manager: "BotManager", bot_id: int, max_conflicts: int = 10) -> None:
        self._manager = manager
        self._bot_id = bot_id
        self._max_conflicts = max_conflicts
        self._conflict_count = 0
        self._triggered = False

    async def __call__(self, make_request, bot, method):
        try:
            result = await make_request(bot, method)
            if isinstance(method, GetUpdates):
                self._conflict_count = 0
            return result
        except TelegramUnauthorizedError as e:
            if not self._triggered:
                self._triggered = True
                asyncio.create_task(
                    self._manager._handle_dead_bot(
                        self._bot_id,
                        reason="unauthorized",
                        error=str(e),
                    )
                )
            raise
        except TelegramConflictError as e:
            if isinstance(method, GetUpdates):
                self._conflict_count += 1
                if self._conflict_count >= self._max_conflicts and not self._triggered:
                    self._triggered = True
                    asyncio.create_task(
                        self._manager._handle_dead_bot(
                            self._bot_id,
                            reason="conflict",
                            error=str(e),
                        )
                    )
            raise


class BotManager:
    """Manages lifecycle of all registered child (contact) bots."""

    def __init__(
        self,
        settings: Settings,
        redis: Redis,
        bot_repo: BotRepository,
        owner_repo: OwnerRepository,
        user_repo: BotUserRepository,
        msg_map_repo: MessageMapRepository,
        broadcast_repo: BroadcastRepository,
        app_settings: AppSettingsRepository,
        owner_alerts: OwnerAlertService,
        entitlement: EntitlementService | None = None,
    ) -> None:
        self._settings = settings
        self._redis = redis
        self._bot_repo = bot_repo
        self._owner_repo = owner_repo
        self._user_repo = user_repo
        self._msg_map_repo = msg_map_repo
        self._broadcast_repo = broadcast_repo
        self._app_settings = app_settings
        self._owner_alerts = owner_alerts
        self._entitlement = entitlement
        self._master_bot: Bot | None = None
        self._instances: dict[int, ChildBotInstance] = {}
        self._stopping_dead: set[int] = set()
        self._web_app: web.Application | None = None
        self._relay = RelayService(bot_repo, user_repo, msg_map_repo)

    def set_master_bot(self, master_bot: Bot) -> None:
        self._master_bot = master_bot
        self._relay.set_owner_notifier(self._owner_alerts, master_bot)

    def attach_web_app(self, app: web.Application) -> None:
        self._web_app = app

    def set_entitlement(self, entitlement: EntitlementService) -> None:
        self._entitlement = entitlement

    @property
    def relay(self) -> RelayService:
        return self._relay

    @property
    def instances(self) -> dict[int, ChildBotInstance]:
        return self._instances

    def get_bot(self, bot_id: int) -> Bot | None:
        inst = self._instances.get(bot_id)
        return inst.bot if inst else None

    async def start_all(self) -> None:
        bots = await self._bot_repo.get_all_active()
        logger.info("Starting %d active child bots", len(bots))
        for bot_doc in bots:
            try:
                await self.start_bot(bot_doc)
            except TelegramUnauthorizedError as e:
                logger.warning(
                    "Disconnecting unauthorized bot %s (@%s): %s",
                    bot_doc.get("bot_id"),
                    bot_doc.get("username"),
                    e,
                )
                await self._bot_repo.update(
                    bot_doc["bot_id"],
                    status="disconnected",
                    disconnect_reason="unauthorized",
                )
                await self._owner_alerts.notify_once(
                    self._master_bot,
                    bot_doc["owner_id"],
                    bot_doc["bot_id"],
                    bot_doc.get("username") or "bot",
                    "unauthorized",
                    "Your bot token was revoked or became unauthorized. "
                    "It has been disconnected; reconnect with a valid token from /mybots.",
                )
            except Exception as e:
                logger.error("Failed to start bot %s: %s", bot_doc.get("username"), e)
                await self._owner_alerts.notify_once(
                    self._master_bot,
                    bot_doc["owner_id"],
                    bot_doc["bot_id"],
                    bot_doc.get("username") or "bot",
                    "start_failed",
                    f"Your bot could not start on the server: {e}",
                )

    async def start_bot(self, bot_doc: dict) -> ChildBotInstance:
        bot_id = bot_doc["bot_id"]
        if bot_id in self._instances:
            await self.stop_bot(bot_id)

        token = decrypt_token(bot_doc["token_encrypted"], self._settings.token_encryption_key)
        # No default parse_mode — avoids breaking media captions on send_copy/send_photo
        bot = Bot(token=token, default=DefaultBotProperties())
        bot.session.middleware(_PollingGuardMiddleware(self, bot_id))
        try:
            me = await bot.get_me()
        except Exception:
            # Always close the aiohttp session to avoid "Unclosed client session" warnings
            await bot.session.close()
            raise

        storage = RedisStorage(
            redis=self._redis,
            key_builder=DefaultKeyBuilder(prefix=f"child:{bot_id}"),
        )
        dp = Dispatcher(storage=storage)

        middleware = ChildBotMiddleware(
            bot_doc=bot_doc,
            relay=self._relay,
            bot_repo=self._bot_repo,
            user_repo=self._user_repo,
            broadcast_repo=self._broadcast_repo,
            entitlement=self._entitlement,
            app_settings=self._app_settings,
        )
        dp.message.middleware(middleware)
        dp.callback_query.middleware(middleware)

        router = create_child_router()
        dp.include_router(router)

        @dp.errors()
        async def child_dispatcher_error(event: ErrorEvent) -> bool:
            logger.exception(
                "Child bot %s unhandled error: %s",
                bot_id,
                event.exception,
            )
            await self._owner_alerts.notify_once(
                self._master_bot,
                bot_doc["owner_id"],
                bot_id,
                bot_doc.get("username") or "bot",
                "handler_error",
                "Your bot stopped processing messages due to an error. "
                "Try reconnecting from /mybots if users report no replies.",
            )
            return True

        instance = ChildBotInstance(
            bot_id=bot_id,
            bot=bot,
            dispatcher=dp,
            username=me.username or bot_doc.get("username", ""),
        )
        self._instances[bot_id] = instance

        if self._settings.is_production:
            webhook_path = f"/webhook/child/{bot_id}"
            host = (self._settings.webhook_host or "").rstrip("/")
            await bot.set_webhook(
                url=f"{host}{webhook_path}",
                secret_token=self._settings.webhook_secret,
            )
        else:
            instance.task = asyncio.create_task(
                self._poll(instance),
                name=f"child-bot-{bot_id}",
            )
        await self._owner_alerts.clear_bot(bot_id)
        logger.info("Started child bot @%s (id=%s)", instance.username, bot_id)
        return instance

    async def _poll(self, instance: ChildBotInstance) -> None:
        try:
            await instance.bot.delete_webhook(drop_pending_updates=False)
            await instance.dispatcher.start_polling(
                instance.bot,
                handle_signals=False,
            )
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error("Polling crashed for bot %s: %s", instance.bot_id, e)
            bot_doc = await self._bot_repo.get_by_id(instance.bot_id)
            if bot_doc:
                await self._owner_alerts.notify_once(
                    self._master_bot,
                    bot_doc["owner_id"],
                    instance.bot_id,
                    bot_doc.get("username") or "bot",
                    "poll_crashed",
                    f"Your bot polling loop stopped: {e}",
                )

    async def _handle_dead_bot(self, bot_id: int, reason: str, error: str) -> None:
        if bot_id in self._stopping_dead:
            return
        self._stopping_dead.add(bot_id)
        try:
            logger.warning(
                "Stopping child bot %s due to %s: %s",
                bot_id,
                reason,
                error,
            )
            await self._bot_repo.update(
                bot_id,
                status="disconnected",
                disconnect_reason=reason,
            )
            bot_doc = await self._bot_repo.get_by_id(bot_id)
            if bot_doc:
                msg = (
                    "Your bot token was revoked or became unauthorized. Polling has been stopped. "
                    "Please reconnect with a valid token from /mybots."
                    if reason == "unauthorized"
                    else "Your bot token is already polling on another server (Telegram conflict). "
                    "Polling was stopped here; reconnect from /mybots if needed."
                )
                await self._owner_alerts.notify_once(
                    self._master_bot,
                    bot_doc["owner_id"],
                    bot_id,
                    bot_doc.get("username") or "bot",
                    reason,
                    msg,
                )
            await self.stop_bot(bot_id)
        except Exception as exc:
            logger.error("Failed handling dead bot %s: %s", bot_id, exc)
        finally:
            self._stopping_dead.discard(bot_id)

    async def stop_bot(self, bot_id: int) -> None:
        instance = self._instances.pop(bot_id, None)
        if not instance:
            return
        if instance.task:
            instance.task.cancel()
            try:
                await instance.task
            except asyncio.CancelledError:
                pass
        try:
            await instance.bot.delete_webhook(drop_pending_updates=False)
        except Exception:
            pass
        await instance.bot.session.close()
        logger.info("Stopped child bot %s", bot_id)

    async def reload_bot(self, bot_id: int) -> None:
        bot_doc = await self._bot_repo.get_by_id(bot_id)
        if bot_doc and bot_doc.get("status") == "active":
            await self.start_bot(bot_doc)
        else:
            await self.stop_bot(bot_id)

    async def shutdown(self) -> None:
        for bot_id in list(self._instances.keys()):
            await self.stop_bot(bot_id)
