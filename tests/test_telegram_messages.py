import asyncio
import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from aiogram import Bot
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.methods import DeleteMessage, EditMessageText, SendMessage
from aiogram.types import InlineKeyboardMarkup, ReplyKeyboardRemove

from database import Database
from models import Event
from notifications import NotificationDispatcher
from telegram_messages import MessagePanel


@pytest.fixture
def transport():
    bot = Mock(spec=Bot)
    bot.id = 123456
    bot.send_message = AsyncMock(return_value=SimpleNamespace(message_id=99))
    bot.edit_message_text = AsyncMock(return_value=True)
    bot.delete_message = AsyncMock(return_value=True)
    return bot


async def test_repeated_content_is_local_and_new_content_edits_same_post(db, transport):
    panel = MessagePanel(db, transport)
    await panel.send_message(123, "Сьогодні")
    await panel.send_message(123, "Сьогодні")
    transport.send_message.assert_awaited_once()
    transport.edit_message_text.assert_not_awaited()
    await panel.send_message(123, "Завтра")
    assert transport.edit_message_text.await_args.kwargs["message_id"] == 99
    assert transport.edit_message_text.await_args.kwargs["text"] == "Завтра"
    await panel.send_message(123, "Завтра")
    transport.edit_message_text.assert_awaited_once()


async def test_message_identity_and_content_survive_database_restart(config, transport):
    db = Database(config.database_path)
    try:
        await MessagePanel(db, transport).send_message(123, "Сьогодні")
    finally:
        db.close()
    db = Database(config.database_path)
    try:
        panel = MessagePanel(db, transport)
        await panel.send_message(123, "Сьогодні")
        transport.edit_message_text.assert_not_awaited()
        await panel.send_message(123, "Завтра")
        transport.send_message.assert_awaited_once()
        assert transport.edit_message_text.await_args.kwargs["message_id"] == 99
    finally:
        db.close()


async def test_explicit_new_menu_always_sends_even_with_identical_content(db, transport):
    panel = MessagePanel(db, transport)
    await panel.send_message(123, "Меню", new_menu=True)
    transport.send_message.return_value = SimpleNamespace(message_id=100)
    await panel.send_message(123, "Меню", new_menu=True)
    assert transport.send_message.await_count == 3  # One cleanup message, two actual menus.
    transport.edit_message_text.assert_not_awaited()
    await panel.send_message(123, "Завтра")
    assert transport.edit_message_text.await_args.kwargs["message_id"] == 100


async def test_new_command_message_bypasses_digest_without_keyboard_cleanup(db, transport):
    panel = MessagePanel(db, transport)
    await panel.send_message(123, "Сьогодні", new_message=True)
    await panel.send_message(123, "Сьогодні", new_message=True)
    assert transport.send_message.await_count == 2
    transport.edit_message_text.assert_not_awaited()
    transport.delete_message.assert_not_awaited()
    assert all(
        isinstance(call.kwargs["reply_markup"], InlineKeyboardMarkup)
        for call in transport.send_message.await_args_list
    )


async def test_inline_edit_targets_old_post_even_if_latest_digest_matches(db, transport):
    panel = MessagePanel(db, transport)
    await panel.send_message(123, "Завтра", new_message=True)
    previous = db.get_meta("telegram_panel:123456:123")
    await panel.send_message(123, "Завтра", message_id=77)
    transport.edit_message_text.assert_awaited_once()
    assert transport.edit_message_text.await_args.kwargs["message_id"] == 77
    transport.send_message.assert_awaited_once()
    assert db.get_meta("telegram_panel:123456:123") == previous
    # Editing the old post must not invalidate the cache for the current post.
    await panel.send_message(123, "Завтра", message_id=99)
    transport.edit_message_text.assert_awaited_once()


async def test_inline_edit_without_saved_menu_never_creates_a_new_post(db, transport):
    await MessagePanel(db, transport).send_message(123, "Сьогодні", message_id=77)
    transport.edit_message_text.assert_awaited_once()
    assert transport.edit_message_text.await_args.kwargs["message_id"] == 77
    transport.send_message.assert_not_awaited()


@pytest.mark.parametrize("error", ["message to edit not found", "message can't be edited"])
async def test_missing_inline_target_never_sends_a_replacement(db, transport, error):
    transport.edit_message_text.side_effect = TelegramBadRequest(
        method=EditMessageText(chat_id=123, message_id=77, text="Завтра"), message=error,
    )
    with pytest.raises(TelegramBadRequest):
        await MessagePanel(db, transport).send_message(123, "Завтра", message_id=77)
    transport.send_message.assert_not_awaited()


async def test_existing_menu_removes_legacy_keyboard_and_deletes_only_temporary_message(
    db, transport,
):
    db.set_meta("telegram_panel:123456:123", json.dumps({"message_id": 7, "digest": "legacy"}))
    transport.send_message.side_effect = [SimpleNamespace(message_id=i) for i in (98, 99, 100)]
    panel = MessagePanel(db, transport)
    await panel.send_message(123, "Меню", new_menu=True)
    cleanup, menu = [call.kwargs for call in transport.send_message.await_args_list]
    assert isinstance(cleanup["reply_markup"], ReplyKeyboardRemove)
    assert cleanup["reply_markup"].remove_keyboard is True
    assert cleanup["reply_markup"].selective is False
    assert cleanup["disable_notification"] is True
    assert menu["text"] == "Меню"
    assert isinstance(menu["reply_markup"], InlineKeyboardMarkup)
    transport.delete_message.assert_awaited_once_with(
        chat_id=123, message_id=98, request_timeout=20,
    )
    transport.edit_message_text.assert_not_awaited()

    await panel.send_message(123, "Меню", new_menu=True)
    assert transport.send_message.await_count == 3
    assert isinstance(
        transport.send_message.await_args.kwargs["reply_markup"], InlineKeyboardMarkup,
    )
    transport.delete_message.assert_awaited_once()
    await panel.send_message(123, "Меню")
    transport.edit_message_text.assert_not_awaited()


async def test_keyboard_removal_survives_database_restart(config, transport):
    database = Database(config.database_path)
    try:
        await MessagePanel(database, transport).send_message(123, "Меню", new_menu=True)
    finally:
        database.close()
    database = Database(config.database_path)
    try:
        await MessagePanel(database, transport).send_message(123, "Меню", new_menu=True)
    finally:
        database.close()
    assert transport.send_message.await_count == 3
    assert isinstance(
        transport.send_message.await_args_list[0].kwargs["reply_markup"], ReplyKeyboardRemove,
    )
    assert isinstance(
        transport.send_message.await_args_list[1].kwargs["reply_markup"], InlineKeyboardMarkup,
    )
    assert isinstance(
        transport.send_message.await_args_list[2].kwargs["reply_markup"], InlineKeyboardMarkup,
    )
    transport.delete_message.assert_awaited_once()


@pytest.mark.parametrize("error_type,extra", [
    (TelegramNetworkError, {}), (TelegramServerError, {}),
    (TelegramRetryAfter, {"retry_after": 30}),
])
async def test_failed_cleanup_deletion_preserves_menu_and_confirmed_removal(
    db, transport, error_type, extra,
):
    transport.send_message.side_effect = [SimpleNamespace(message_id=i) for i in (98, 99, 100)]
    transport.delete_message.side_effect = error_type(
        method=DeleteMessage(chat_id=123, message_id=98), message="Unavailable", **extra,
    )
    panel = MessagePanel(db, transport)
    await panel.send_message(123, "Меню", new_menu=True)
    assert transport.send_message.await_count == 2
    await panel.send_message(123, "Меню")
    transport.edit_message_text.assert_not_awaited()
    await panel.send_message(123, "Завтра")
    assert transport.edit_message_text.await_args.kwargs["message_id"] == 99
    transport.delete_message.side_effect = None
    await MessagePanel(db, transport).send_message(123, "Меню", new_menu=True)
    assert transport.send_message.await_count == 3
    assert transport.delete_message.await_count == 2
    assert transport.delete_message.await_args.kwargs["message_id"] == 98
    assert isinstance(
        transport.send_message.await_args.kwargs["reply_markup"], InlineKeyboardMarkup,
    )


async def test_already_deleted_cleanup_message_is_not_retried(db, transport):
    transport.delete_message.side_effect = TelegramBadRequest(
        method=DeleteMessage(chat_id=123, message_id=99),
        message="Bad Request: message to delete not found",
    )
    panel = MessagePanel(db, transport)
    await panel.send_message(123, "Меню", new_menu=True)
    await panel.send_message(123, "Меню", new_menu=True)
    transport.delete_message.assert_awaited_once()
    assert transport.send_message.await_count == 3


async def test_concurrent_explicit_menus_remove_keyboard_only_once(db, transport):
    panel = MessagePanel(db, transport)
    await asyncio.gather(*(panel.send_message(123, "Меню", new_menu=True) for _ in range(2)))
    assert transport.send_message.await_count == 3
    markups = [call.kwargs["reply_markup"] for call in transport.send_message.await_args_list]
    assert isinstance(markups[0], ReplyKeyboardRemove)
    assert isinstance(markups[1], InlineKeyboardMarkup)
    assert isinstance(markups[2], InlineKeyboardMarkup)
    transport.delete_message.assert_awaited_once()


async def test_failed_new_menu_preserves_previous_menu_state(db, transport):
    panel = MessagePanel(db, transport)
    await panel.send_message(123, "Меню")
    transport.send_message.side_effect = TelegramNetworkError(
        method=SendMessage(chat_id=123, text="Меню"), message="Timeout",
    )
    with pytest.raises(TelegramNetworkError):
        await panel.send_message(123, "Меню", new_menu=True)
    await panel.send_message(123, "Завтра")
    assert transport.send_message.await_count == 2  # No automatic retry of an ambiguous send.
    assert transport.edit_message_text.await_args.kwargs["message_id"] == 99
    transport.delete_message.assert_not_awaited()
    transport.send_message.side_effect = None
    await panel.send_message(123, "Меню", new_menu=True)
    assert isinstance(
        transport.send_message.await_args_list[-2].kwargs["reply_markup"], ReplyKeyboardRemove,
    )
    transport.delete_message.assert_awaited_once()


async def test_failed_menu_send_keeps_confirmed_removal_and_previous_menu(db, transport):
    panel = MessagePanel(db, transport)
    await panel.send_message(123, "Старе меню")
    transport.send_message.side_effect = [
        SimpleNamespace(message_id=98),
        TelegramNetworkError(method=SendMessage(chat_id=123, text="Меню"), message="Timeout"),
    ]
    with pytest.raises(TelegramNetworkError):
        await panel.send_message(123, "Меню", new_menu=True)
    transport.delete_message.assert_not_awaited()
    await panel.send_message(123, "Завтра")
    assert transport.edit_message_text.await_args.kwargs["message_id"] == 99
    transport.send_message.side_effect = None
    await panel.send_message(123, "Меню", new_menu=True)
    assert isinstance(
        transport.send_message.await_args.kwargs["reply_markup"], InlineKeyboardMarkup,
    )
    transport.delete_message.assert_awaited_once_with(
        chat_id=123, message_id=98, request_timeout=20,
    )


async def test_concurrent_commands_do_not_create_parallel_menu_posts(db, transport):
    in_flight, peak = 0, 0

    async def respond(**kwargs):
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        await asyncio.sleep(0)
        in_flight -= 1
        return SimpleNamespace(message_id=99)

    transport.send_message.side_effect = respond
    transport.edit_message_text.side_effect = respond
    panel = MessagePanel(db, transport)
    await asyncio.gather(*(panel.send_message(123, f"Оновлення {i}") for i in range(20)))
    assert peak == 1
    transport.send_message.assert_awaited_once()
    assert transport.edit_message_text.await_count == 19
    assert all(
        call.kwargs["message_id"] == 99 for call in transport.edit_message_text.await_args_list
    )


@pytest.mark.parametrize("error_type,extra", [
    (TelegramNetworkError, {}), (TelegramServerError, {}), (TelegramForbiddenError, {}),
    (TelegramRetryAfter, {"retry_after": 30}),
    (TelegramBadRequest, {"message": "can't parse entities"}),
])
async def test_failed_edit_never_falls_back_to_send(db, transport, error_type, extra):
    panel = MessagePanel(db, transport)
    await panel.send_message(123, "Сьогодні")
    transport.edit_message_text.side_effect = error_type(
        method=EditMessageText(chat_id=123, message_id=99, text="Завтра"),
        **{"message": "Unavailable", **extra},
    )
    with pytest.raises(error_type):
        await panel.send_message(123, "Завтра")
    transport.send_message.assert_awaited_once()
    transport.edit_message_text.side_effect = None
    await panel.send_message(123, "Завтра")  # The failed edit must not update the local digest.
    assert transport.edit_message_text.await_count == 2
    assert transport.edit_message_text.await_args.kwargs["message_id"] == 99


async def test_server_not_modified_updates_local_digest_without_sending(db, transport):
    panel = MessagePanel(db, transport)
    await panel.send_message(123, "Сьогодні")
    transport.edit_message_text.side_effect = TelegramBadRequest(
        method=EditMessageText(chat_id=123, message_id=99, text="Завтра"),
        message="Bad Request: message is not modified",
    )
    await panel.send_message(123, "Завтра")
    await panel.send_message(123, "Завтра")
    transport.send_message.assert_awaited_once()
    transport.edit_message_text.assert_awaited_once()


@pytest.mark.parametrize("error", ["message to edit not found", "message can't be edited"])
@pytest.mark.parametrize("new_menu", [False, True])
async def test_missing_or_uneditable_menu_is_replaced(
    db, transport, error, new_menu,
):
    panel = MessagePanel(db, transport)
    await panel.send_message(123, "Меню", new_menu=new_menu)
    transport.edit_message_text.side_effect = TelegramBadRequest(
        method=EditMessageText(chat_id=123, message_id=99, text="Завтра"), message=error,
    )
    transport.send_message.return_value = SimpleNamespace(message_id=100)
    await panel.send_message(123, "Завтра")
    assert transport.send_message.await_count == 2 + int(new_menu)
    transport.edit_message_text.assert_awaited_once()
    transport.edit_message_text.side_effect = None
    await panel.send_message(123, "Ліфт")
    assert transport.edit_message_text.await_args.kwargs["message_id"] == 100
    await panel.send_message(123, "Меню", new_menu=True)
    transport.delete_message.assert_awaited_once()
    assert isinstance(
        transport.send_message.await_args.kwargs["reply_markup"], InlineKeyboardMarkup,
    )


@pytest.mark.parametrize("kind", ["morning", "change", "warning_home", "warning_lift"])
async def test_outbox_sends_permanent_alerts_and_preserves_menu(db, transport, now, kind):
    panel = MessagePanel(db, transport)
    await panel.send_message(123, "Меню")
    transport.send_message.return_value = SimpleNamespace(message_id=100)
    db.enqueue([
        Event(f"{kind}-{i}", kind, 123, now, now + timedelta(hours=1), "Нагадування")
        for i in range(2)
    ])
    dispatcher = NotificationDispatcher(db, transport)
    await dispatcher.dispatch(now)
    await dispatcher.dispatch(now)
    assert transport.send_message.await_count == 3  # Menu and two distinct events.
    transport.edit_message_text.assert_not_awaited()
    for call in transport.send_message.await_args_list[1:]:
        assert call.kwargs["text"] == "Нагадування"
        assert call.kwargs["disable_notification"] is False
        assert call.kwargs.get("reply_markup") is None
    # A later command still edits the menu, never a notification.
    await panel.send_message(123, "Завтра")
    transport.edit_message_text.assert_awaited_once()
    assert transport.edit_message_text.await_args.kwargs["message_id"] == 99
    assert transport.edit_message_text.await_args.kwargs["text"] == "Завтра"
    assert db.delivery_counts() == {"sent": 2}


@pytest.mark.parametrize("new_menu", [False, True])
async def test_distinct_chats_and_tokens_do_not_share_message_ids(db, transport, new_menu):
    panel = MessagePanel(db, transport)
    await panel.send_message(123, "Меню", new_menu=new_menu)
    await panel.send_message(456, "Меню", new_menu=new_menu)
    transport.id = 654321
    await MessagePanel(db, transport).send_message(123, "Меню", new_menu=new_menu)
    assert transport.send_message.await_count == (6 if new_menu else 3)
    transport.edit_message_text.assert_not_awaited()
    assert transport.delete_message.await_count == (3 if new_menu else 0)
