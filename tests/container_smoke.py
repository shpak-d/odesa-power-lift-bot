"""Run the real container lifecycle with offline DTEK and Telegram responses."""

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from aiogram import Bot
from aiogram.methods import GetMe, GetUpdates, GetWebhookInfo, SendMessage, SetMyCommands
from aiogram.types import BotFullInfo, Chat, Message, WebhookInfo

from config import Config
from main import run
from models import DaySchedule


async def fetch(provider, now):
    day = now.astimezone(provider.config.timezone).date()
    return [
        DaySchedule(
            provider.config.operator_id, queue, day + timedelta(days=offset),
            "missing", (), (), now, None, "https://example.invalid/offline-smoke",
        )
        for queue in provider.config.queues
        for offset in (0, 1)
    ]


async def request(bot, method, request_timeout=None):
    if isinstance(method, GetMe):
        return BotFullInfo.model_construct(id=123456, is_bot=True, first_name="Offline smoke")
    if isinstance(method, GetWebhookInfo):
        return WebhookInfo(url="", has_custom_certificate=False, pending_update_count=0)
    if isinstance(method, SetMyCommands):
        return True
    if isinstance(method, GetUpdates):
        assert method.timeout == 50
        await asyncio.sleep(1)
        return []
    if isinstance(method, SendMessage):
        return Message(
            message_id=1, date=datetime.now(UTC),
            chat=Chat(id=method.chat_id, type="private"), text=method.text,
        )
    raise AssertionError(f"Unexpected offline smoke method: {type(method).__name__}")


if __name__ == "__main__":
    with (
        patch("main.HttpScheduleProvider.fetch", fetch),
        patch.object(Bot, "__call__", request),
    ):
        asyncio.run(run(Config.from_env()))
