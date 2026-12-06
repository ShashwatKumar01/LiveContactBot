import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.exceptions import TelegramConflictError, TelegramUnauthorizedError
from aiogram.methods import GetUpdates

from app.services.bot_manager import BotManager, _PollingGuardMiddleware


def _make_manager():
    return BotManager(
        settings=MagicMock(),
        redis=MagicMock(),
        bot_repo=AsyncMock(),
        owner_repo=AsyncMock(),
        user_repo=AsyncMock(),
        msg_map_repo=AsyncMock(),
        broadcast_repo=AsyncMock(),
        app_settings=AsyncMock(),
        owner_alerts=AsyncMock(),
    )


@pytest.mark.asyncio
async def test_polling_guard_stops_on_unauthorized():
    manager = _make_manager()
    manager._handle_dead_bot = AsyncMock()
    guard = _PollingGuardMiddleware(manager, bot_id=12345)

    async def failing_request(bot, method):
        raise TelegramUnauthorizedError(method=method, message="Unauthorized")

    with pytest.raises(TelegramUnauthorizedError):
        await guard(failing_request, MagicMock(), GetUpdates())

    await asyncio.sleep(0)
    manager._handle_dead_bot.assert_awaited_once()
    args, kwargs = manager._handle_dead_bot.call_args
    assert args[0] == 12345
    assert kwargs["reason"] == "unauthorized"


@pytest.mark.asyncio
async def test_polling_guard_stops_after_max_conflicts():
    manager = _make_manager()
    manager._handle_dead_bot = AsyncMock()
    guard = _PollingGuardMiddleware(manager, bot_id=67890, max_conflicts=3)

    async def conflict_request(bot, method):
        raise TelegramConflictError(method=method, message="Conflict")

    for _ in range(2):
        with pytest.raises(TelegramConflictError):
            await guard(conflict_request, MagicMock(), GetUpdates())
        await asyncio.sleep(0)
    manager._handle_dead_bot.assert_not_called()

    with pytest.raises(TelegramConflictError):
        await guard(conflict_request, MagicMock(), GetUpdates())
    await asyncio.sleep(0)
    manager._handle_dead_bot.assert_awaited_once()
    assert manager._handle_dead_bot.call_args.kwargs["reason"] == "conflict"


@pytest.mark.asyncio
async def test_handle_dead_bot_disconnects_and_closes_session():
    manager = _make_manager()
    manager._bot_repo.get_by_id = AsyncMock(
        return_value={"bot_id": 111, "owner_id": 222, "username": "deadbot"}
    )
    inst = MagicMock()
    inst.task = None
    inst.bot = MagicMock()
    inst.bot.delete_webhook = AsyncMock(
        side_effect=TelegramUnauthorizedError(method=GetUpdates(), message="Unauthorized")
    )
    inst.bot.session = MagicMock()
    inst.bot.session.close = AsyncMock()
    manager._instances[111] = inst

    await manager._handle_dead_bot(111, reason="unauthorized", error="Unauthorized")

    manager._bot_repo.update.assert_awaited_once_with(
        111, status="disconnected", disconnect_reason="unauthorized"
    )
    manager._owner_alerts.notify_once.assert_awaited_once()
    inst.bot.session.close.assert_awaited_once()
