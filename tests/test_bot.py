import json
from collections.abc import AsyncGenerator
from datetime import UTC, datetime

import pytest
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import TelegramConflictError
from aiogram.methods import (
    AnswerCallbackQuery,
    DeleteMessage,
    EditMessageText,
    GetUpdates,
    SendMessage,
)
from aiogram.types import (
    CallbackQuery,
    Chat,
    InlineKeyboardMarkup,
    Message,
    ReplyKeyboardRemove,
    Update,
    User,
)
from conftest import batch

from bot import create_router
from main import GuardedBot
from models import Event
from notifications import NotificationDispatcher


class LocalTelegramSession(BaseSession):
    def __init__(self):
        super().__init__()
        self.sent = []

    async def close(self) -> None:
        pass

    async def make_request(self, bot, method, timeout=None):  # noqa: ASYNC109 - aiogram interface
        assert isinstance(method, (
            SendMessage, EditMessageText, DeleteMessage, AnswerCallbackQuery,
        )), (
            "Unexpected Telegram call in an offline test"
        )
        self.sent.append(method)
        if isinstance(method, (AnswerCallbackQuery, DeleteMessage)):
            return True
        return Message(
            message_id=(
                method.message_id
                if isinstance(method, EditMessageText)
                else len(self.sent)
            ),
            date=datetime.now(UTC),
            chat=Chat(id=method.chat_id, type="private"),
            text=getattr(method, "text", None),
        )

    async def stream_content(self, *args, **kwargs) -> AsyncGenerator[bytes, None]:
        yield b""


@pytest.mark.parametrize(
    "command,count,expected",
    [
        ("/start", 3, "Моніторинг налаштовано"),
        ("/menu", 3, "Оберіть дію"),
        ("/today", 1, "Електроенергія"),
        ("/tomorrow", 1, "Електроенергія"),
        ("/lift", 1, "Прогноз ліфта"),
        ("/status", 1, "Стан моніторингу"),
        ("/ping", 1, "Бот працює"),
        ("/help", 1, "Бот стежить"),
        ("Сьогодні", 1, "Електроенергія"),
        ("Завтра", 1, "Електроенергія"),
        ("Ліфт", 1, "Прогноз ліфта"),
        ("Стан моніторингу", 1, "Стан моніторингу"),
        ("Перевірити бота", 1, "Бот працює"),
        ("Допомога", 1, "Бот стежить"),
    ],
)
@pytest.mark.parametrize("chat_id", [123, 999])
async def test_commands_through_real_aiogram_dispatcher(
    config,
    db,
    make_schedule,
    now,
    command,
    count,
    expected,
    chat_id,
):
    db.apply_schedules(batch(make_schedule), now, lambda _: [])
    session = LocalTelegramSession()
    bot = Bot(config.bot_token, session=session, default=DefaultBotProperties(parse_mode="HTML"))
    dispatcher = Dispatcher()
    dispatcher.include_router(create_router(config, db))
    update = Update(
        update_id=1,
        message=Message(
            message_id=1,
            date=now,
            chat=Chat(id=chat_id, type="private"),
            text=command,
        ),
    )
    try:
        await dispatcher.feed_update(bot, update)
        if chat_id == 999:
            assert not session.sent
            return
        assert len(session.sent) == count
        reply = next(method for method in reversed(session.sent) if isinstance(method, SendMessage))
        assert expected in reply.text
        assert config.bot_token not in reply.text
        for response in session.sent:
            if isinstance(response, DeleteMessage):
                continue
            keyboard = response.reply_markup
            if isinstance(keyboard, ReplyKeyboardRemove):
                assert keyboard.remove_keyboard is True
                assert isinstance(response, SendMessage)
                continue
            assert isinstance(keyboard, InlineKeyboardMarkup)
            assert {button.text for row in keyboard.inline_keyboard for button in row} == {
                "Сьогодні", "Завтра", "Ліфт", "Стан моніторингу", "Перевірити бота", "Допомога",
            }
    finally:
        await session.close()


@pytest.mark.parametrize("chat_id", [123, 999])
@pytest.mark.parametrize("action,expected", [
    ("today", "Електроенергія"), ("tomorrow", "Електроенергія"),
    ("lift", "Прогноз ліфта"), ("status", "Джерело:"),
    ("ping", "Бот працює"), ("help", "Бот стежить"),
])
async def test_inline_buttons_edit_one_post_and_keep_access_control(
    config, db, make_schedule, now, chat_id, action, expected,
):
    db.apply_schedules(batch(make_schedule), now, lambda _: [])
    session = LocalTelegramSession()
    bot = Bot(config.bot_token, session=session)
    dispatcher = Dispatcher()
    dispatcher.include_router(create_router(config, db))
    message = Message(message_id=10, date=now, chat=Chat(id=chat_id, type="private"), text="/menu")
    try:
        await dispatcher.feed_update(bot, Update(update_id=1, message=message))
        callback_data = f"nav:{action}"
        if chat_id == 123:
            menu = next(
                method for method in session.sent
                if isinstance(method, SendMessage)
                and isinstance(method.reply_markup, InlineKeyboardMarkup)
            )
            # Use a button actually sent to Telegram, rather than a fabricated callback.
            button = next(
                button for row in menu.reply_markup.inline_keyboard for button in row
                if button.callback_data == callback_data
            )
            callback_data = button.callback_data
        callback = CallbackQuery(
            id="test-button", from_user=User(id=chat_id, is_bot=False, first_name="Test"),
            chat_instance="test-chat", message=message.model_copy(update={"message_id": 2}),
            data=callback_data,
        )
        await dispatcher.feed_update(bot, Update(update_id=2, callback_query=callback))
        if chat_id == 999:
            assert not session.sent
            return
        assert [type(method) for method in session.sent] == [
            SendMessage, SendMessage, DeleteMessage, AnswerCallbackQuery, EditMessageText,
        ]
        assert session.sent[2].message_id == 1  # Delete only the temporary cleanup message.
        assert session.sent[-1].message_id == 2
        assert expected in session.sent[-1].text
        if action in {"today", "tomorrow", "lift"}:
            assert "Джерело:" not in session.sent[-1].text
            assert "https://www.dtek-oem.com.ua" not in session.sent[-1].text
        if action == "status":
            assert "https://www.dtek-oem.com.ua" in session.sent[-1].text
        if action == "lift":
            assert "24.11.2026" in session.sent[-1].text
            assert "25.11.2026" in session.sent[-1].text
        button_response = session.sent[-1].text
        # The matching slash command must produce the same result in a fresh menu.
        await dispatcher.feed_update(bot, Update(update_id=3, message=message))
        await dispatcher.feed_update(bot, Update(
            update_id=4, message=message.model_copy(update={"text": f"/{action}"}),
        ))
        assert isinstance(session.sent[-1], SendMessage)
        assert session.sent[-1].text == button_response
    finally:
        await session.close()


@pytest.mark.parametrize("command", ["/start", "/menu"])
async def test_explicit_menus_move_to_bottom_and_old_buttons_edit_their_own_post(
    config, db, now, command,
):
    session = LocalTelegramSession()
    bot = Bot(config.bot_token, session=session)

    def dispatcher():
        result = Dispatcher()
        result.include_router(create_router(config, db))
        return result

    current = dispatcher()
    message = Message(message_id=10, date=now, chat=Chat(id=123, type="private"), text=command)
    try:
        await current.feed_update(bot, Update(update_id=1, message=message))
        db.enqueue([Event("change:test", "change", 123, now, now.replace(hour=6), "Зміна")])
        await NotificationDispatcher(db, bot).dispatch(now)
        await current.feed_update(bot, Update(update_id=2, message=message))
        assert [type(method) for method in session.sent] == [
            SendMessage, SendMessage, DeleteMessage, SendMessage, SendMessage,
        ]
        assert session.sent[3].text == "Зміна"
        assert session.sent[3].disable_notification is False
        assert session.sent[3].reply_markup is None
        # Recreating the router must not redirect an old button to the latest menu.
        current = dispatcher()
        callback = CallbackQuery(
            id="old-button", from_user=User(id=123, is_bot=False, first_name="Test"),
            chat_instance="test-chat", message=message.model_copy(update={"message_id": 2}),
            data="nav:help",
        )
        await current.feed_update(bot, Update(update_id=3, callback_query=callback))
        assert [type(method) for method in session.sent[-2:]] == [
            AnswerCallbackQuery, EditMessageText,
        ]
        assert session.sent[-1].message_id == 2
        assert "Бот стежить" in session.sent[-1].text
        assert json.loads(db.get_meta(f"telegram_panel:{bot.id}:123"))["message_id"] == 5
    finally:
        await session.close()


@pytest.mark.parametrize("command", [
    "/start", "/menu", "/today", "/tomorrow", "/lift", "/status", "/ping", "/help",
])
async def test_repeated_commands_always_send_new_messages(config, db, now, command):
    session = LocalTelegramSession()
    bot = Bot(config.bot_token, session=session)
    dispatcher = Dispatcher()
    dispatcher.include_router(create_router(config, db))
    message = Message(message_id=10, date=now, chat=Chat(id=123, type="private"), text="/menu")
    try:
        await dispatcher.feed_update(bot, Update(update_id=1, message=message))
        initial_requests = len(session.sent)
        for update_id in (2, 3):
            await dispatcher.feed_update(bot, Update(
                update_id=update_id, message=message.model_copy(update={"text": command}),
            ))
        replies = session.sent[initial_requests:]
        assert [type(method) for method in replies] == [SendMessage, SendMessage]
        assert replies[0].text == replies[1].text
        assert all(isinstance(method.reply_markup, InlineKeyboardMarkup) for method in replies)
    finally:
        await session.close()


async def test_polling_conflict_signals_shutdown(config, db, monkeypatch):
    import asyncio

    async def conflict_call(self, method, request_timeout=None):
        raise TelegramConflictError(method=method, message="Other polling instance")

    monkeypatch.setattr(Bot, "__call__", conflict_call)
    signal = asyncio.Event()
    session = LocalTelegramSession()
    bot = GuardedBot(config.bot_token, db=db, conflict=signal, session=session)
    with pytest.raises(TelegramConflictError):
        await bot(GetUpdates())
    assert signal.is_set()
    assert db.get_meta("heartbeat_polling")
    await session.close()
