"""Persist the latest response and edit the specific post selected by an inline button."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.types import ReplyKeyboardRemove

from database import Database
from telegram_ui import navigation_keyboard

logger = logging.getLogger(__name__)


class MessagePanel:
    def __init__(self, db: Database, bot: Bot):
        self.db, self.bot = db, bot
        self._locks: dict[int, asyncio.Lock] = {}

    async def _remove_legacy_keyboard(self, chat_id: int) -> tuple[str, int | None]:
        key = f"telegram_reply_keyboard_removed:{self.bot.id}:{chat_id}"
        saved = self.db.get_meta(key)
        if saved:
            return key, json.loads(saved).get("message_id")
        # A message carrying ReplyKeyboardRemove cannot later become an editable menu.
        # Keep this one-time message silent and delete it once the inline menu is sent.
        result = await self.bot.send_message(
            chat_id=chat_id, text="Оновлюю кнопки меню…",
            reply_markup=ReplyKeyboardRemove(selective=False),
            disable_notification=True, request_timeout=20,
        )
        self.db.set_meta(key, json.dumps({"message_id": result.message_id}))
        return key, result.message_id

    async def send_message(
        self, chat_id: int, text: str, *, new_menu: bool = False,
        new_message: bool = False, message_id: int | None = None, **kwargs: object,
    ) -> object:
        lock = self._locks.setdefault(chat_id, asyncio.Lock())
        async with lock:
            markup = kwargs.pop("reply_markup", None) or navigation_keyboard()
            kwargs.setdefault("parse_mode", "HTML")
            kwargs.setdefault("request_timeout", 20)
            payload = json.dumps(
                {"text": text, "markup": markup.model_dump(mode="json"),
                 "parse_mode": kwargs["parse_mode"]},
                ensure_ascii=False, sort_keys=True,
            )
            digest = hashlib.sha256(payload.encode()).hexdigest()
            key = f"telegram_panel:{self.bot.id}:{chat_id}"
            saved = self.db.get_meta(key)
            state = json.loads(saved) if saved else None
            is_current = state is not None and state["message_id"] == message_id
            if message_id is not None and not is_current:
                # A button on an older post must never be redirected to the latest menu,
                # nor skipped because that newer post happens to show the same content.
                state = {"message_id": message_id, "digest": None}
            create_new = new_menu or new_message
            if state and state["digest"] == digest and not create_new:
                return state["message_id"]  # No HTTP call for unchanged content.
            if state and not create_new:
                try:
                    result = await self.bot.edit_message_text(
                        chat_id=chat_id, message_id=state["message_id"],
                        text=text, reply_markup=markup, **kwargs,
                    )
                except TelegramBadRequest as exc:
                    error = exc.message.lower()
                    if "message is not modified" in error:
                        result = state["message_id"]
                    elif message_id is None and (
                        "message to edit not found" in error or "message can't be edited" in error
                    ):
                        state = None  # A confirmed missing/uneditable post may be replaced.
                    else:
                        raise
                if state:
                    if message_id is None or is_current:
                        self.db.set_meta(key, json.dumps({**state, "digest": digest}))
                    return result
            # No fallback on timeouts/429/5xx: the edit may already have succeeded.
            cleanup = await self._remove_legacy_keyboard(chat_id) if new_menu else None
            result = await self.bot.send_message(
                chat_id=chat_id, text=text, reply_markup=markup, **kwargs,
            )
            self.db.set_meta(key, json.dumps({"message_id": result.message_id, "digest": digest}))
            if cleanup and cleanup[1] is not None:
                try:
                    await self.bot.delete_message(
                        chat_id=chat_id, message_id=cleanup[1], request_timeout=20,
                    )
                except TelegramAPIError as exc:
                    if isinstance(exc, TelegramBadRequest) and (
                        "message to delete not found" in exc.message.lower()
                    ):
                        self.db.set_meta(cleanup[0], "{}")
                    else:
                        # The menu is already delivered. Retry only deletion on a later
                        # explicit menu command, never the confirmed keyboard removal.
                        logger.warning(
                            "telegram_keyboard_cleanup_pending error=%s", type(exc).__name__,
                        )
                else:
                    self.db.set_meta(cleanup[0], "{}")
            return result
