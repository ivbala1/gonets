"""Тема «Ждёт меня» (WAIT_CHAT_KEY, решение Ивана 17.12.2026): сигнал о
карточке, не решённой за WAIT_NOTE_SEC, его снятие решением, сгоревшая запись
с кнопками «Вернуть» и «Не надо», подбор ждавших при перезапуске."""
from __future__ import annotations

import asyncio
import json
import re
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from telegram.error import BadRequest, TimedOut

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from claude_tg_bot import approval, wait_topic  # noqa: E402
from claude_tg_bot import bot as bot_mod  # noqa: E402

CHAT, THREAD, CARD_MSG = -100123, 7, 5
WAIT_KEY = "-100999:42"
USER = 424242
SEND = ("mcp__telegram__send_message", {"chat_id": "@recruiter", "message": "Добрый день! Удобно в четверг."})


def _fake_bot(*, send=None) -> SimpleNamespace:
    ids = iter(range(100, 200))
    return SimpleNamespace(
        send_message=send or AsyncMock(side_effect=lambda **k: SimpleNamespace(message_id=next(ids))),
        edit_message_text=AsyncMock(), delete_message=AsyncMock(),
    )


def _cfg(state: Path, **over) -> SimpleNamespace:
    base = dict(approve_shared_secret="", primary_chat_id=USER, state_dir=state,
                approve_auto_chat_keys=frozenset(), approve_whitelist_paths=(), approve_timeout_sec=60,
                allowed_user_ids=frozenset({USER}), mcp_auto_allow_re=re.compile(r"(get|list|search)[A-Za-z_]*"),
                telegram_mcp_unit=None, wait_chat_key=WAIT_KEY, wait_note_sec=0.01)
    base.update(over)
    return SimpleNamespace(**base)


def _records(state: Path) -> dict:
    path = state / wait_topic.FILE_NAME
    return json.loads(path.read_text()) if path.exists() else {}


def _run(cfg, bot, *, press: str | None = "allow", press_after: float = 0.0,
         targets: dict | None = None) -> dict:
    """handle_approve с карточкой отправки: нажатие через press_after секунд."""
    registry = approval.ApprovalRegistry()
    application = SimpleNamespace(bot=bot, bot_data={"unattended_sids": set(), "untrusted_sids": set()})
    request = SimpleNamespace(
        app={"cfg": cfg, "application": application, "registry": registry,
             "session_targets": {"sid": (CHAT, THREAD)} if targets is None else targets},
        headers={}, remote="127.0.0.1",
        json=AsyncMock(return_value={"tool_name": SEND[0], "tool_input": SEND[1], "cwd": "/tmp",
                                     "session_id": "sid", "permission_mode": "bypassPermissions"}))

    async def _card(application, cfg, pending):
        pending.telegram_message_id = CARD_MSG
        pending.card_text = "📤 отправка людям от твоего имени\nДобрый день! Удобно в четверг."
        if press is not None:
            asyncio.get_running_loop().call_later(press_after, registry.resolve, pending.approval_id, press)

    async def main() -> dict:
        resp = await approval.handle_approve(request)
        await wait_topic.drain()
        return json.loads(resp.text)

    with patch.object(approval, "send_approval_request", AsyncMock(side_effect=_card)), \
            patch.object(approval.audit, "write_event"), \
            patch.object(approval, "_mark_card_timeout", AsyncMock()):  # правка самой карточки не здесь
        return asyncio.run(main())


def _texts(mock: AsyncMock) -> list[str]:
    return [c.kwargs.get("text") or (c.args[0] if c.args else "") for c in mock.await_args_list]


def _datas(markup) -> list[str]:
    return [b.callback_data for row in markup.inline_keyboard for b in row]


# ---- сигнал и его снятие ----

def test_empty_setting_does_nothing(tmp_path: Path) -> None:
    bot = _fake_bot()
    out = _run(_cfg(tmp_path, wait_chat_key=""), bot, press="allow", press_after=0.1)
    assert out == {"decision": "allow"}
    bot.send_message.assert_not_awaited()
    assert not (tmp_path / wait_topic.FILE_NAME).exists()
    assert wait_topic.start_recovery(bot, _cfg(tmp_path, wait_chat_key="")) is None


def test_decided_before_note_no_signal(tmp_path: Path) -> None:
    bot = _fake_bot()
    out = _run(_cfg(tmp_path, wait_note_sec=30), bot, press="allow")
    assert out == {"decision": "allow"}
    bot.send_message.assert_not_awaited()
    assert _records(tmp_path) == {}


def test_signal_after_note_then_removed_by_decision(tmp_path: Path) -> None:
    bot = _fake_bot()
    seen = {}
    real_put = wait_topic._put

    def put(state, rec):
        real_put(state, rec)
        seen.update(_records(state))
    with patch.object(wait_topic, "_put", side_effect=put):
        out = _run(_cfg(tmp_path), bot, press="deny", press_after=0.2)
    assert out["decision"] == "deny"
    bot.send_message.assert_awaited_once()
    kw = bot.send_message.await_args.kwargs
    assert (kw["chat_id"], kw["message_thread_id"]) == (-100999, 42)
    assert "disable_notification" not in kw  # со звуком
    assert "Ждёт твоего «да»" in kw["text"] and "send_message: @recruiter" in kw["text"]
    assert "https://t.me/c/123/5" in kw["text"]
    assert "reply_markup" not in kw  # без кнопок: решение только на карточке
    # Пока ждала, запись лежала в файле со статусом waiting.
    (rec,) = seen.values()
    assert rec["status"] == wait_topic.WAITING and rec["msg"] == [-100999, 100] and rec["back"] is True
    assert rec["chat"] == CHAT and rec["thread"] == THREAD and "Добрый день" in rec["card"]
    bot.delete_message.assert_awaited_once_with(chat_id=-100999, message_id=100)
    assert _records(tmp_path) == {}


def test_delete_failure_edits_to_closed(tmp_path: Path) -> None:
    bot = _fake_bot()
    bot.delete_message.side_effect = BadRequest("Message can't be deleted for everyone")
    out = _run(_cfg(tmp_path), bot, press="allow", press_after=0.2)
    assert out == {"decision": "allow"}
    text = bot.edit_message_text.await_args.args[0]
    assert "закрыто" in text and bot.edit_message_text.await_args.kwargs["reply_markup"] is None
    assert _records(tmp_path) == {}


def test_card_in_wait_topic_no_signal(tmp_path: Path) -> None:
    bot = _fake_bot()
    _run(_cfg(tmp_path, wait_chat_key=f"{CHAT}:{THREAD}"), bot, press="allow", press_after=0.2)
    bot.send_message.assert_not_awaited()


def test_cancel_of_session_removes_signal(tmp_path: Path) -> None:
    # /cancel и конец рана снимают карточку resolve_by_session: тот же путь «решена».
    bot = _fake_bot()
    out = _run(_cfg(tmp_path), bot, press="deny:cancelled-by-user", press_after=0.2)
    assert out["decision"] == "deny:cancelled-by-user"
    bot.delete_message.assert_awaited_once()
    assert _records(tmp_path) == {}


# ---- срок карточки ----

def test_expired_edits_signal_with_buttons(tmp_path: Path) -> None:
    bot = _fake_bot()
    out = _run(_cfg(tmp_path, approve_timeout_sec=1), bot, press=None)
    assert out["decision"] == "deny" and "не ответил" in out["reason"]
    bot.send_message.assert_awaited_once()  # только сигнал
    call = bot.edit_message_text.await_args
    assert "Сгорело без ответа" in call.args[0] and call.kwargs["message_id"] == 100
    (rec,) = _records(tmp_path).values()
    assert rec["status"] == wait_topic.EXPIRED
    assert _datas(call.kwargs["reply_markup"]) == [f"wtc:{rec['id']}:back", f"wtc:{rec['id']}:drop"]


def test_expired_without_signal_sends_new(tmp_path: Path) -> None:
    bot = _fake_bot()
    _run(_cfg(tmp_path, approve_timeout_sec=1, wait_note_sec=30), bot, press=None)
    bot.send_message.assert_awaited_once()
    kw = bot.send_message.await_args.kwargs
    assert "Сгорело без ответа" in kw["text"] and kw["disable_notification"] is True
    assert len(_datas(kw["reply_markup"])) == 2
    (rec,) = _records(tmp_path).values()
    assert rec["msg"] == [-100999, 100] and rec["status"] == wait_topic.EXPIRED


def test_background_topic_and_unknown_session_get_no_return(tmp_path: Path) -> None:
    for name, over, targets in (
            ("фоновая тема", {"workshop_chat_key": f"{CHAT}:{THREAD}"}, None),
            ("незнакомая сессия", {}, {})):
        bot = _fake_bot()
        state = tmp_path / str(len(name))
        state.mkdir()
        _run(_cfg(state, approve_timeout_sec=1, wait_note_sec=30, **over), bot, press=None, targets=targets)
        kw = bot.send_message.await_args.kwargs
        assert len(_datas(kw["reply_markup"])) == 1, name
        assert _datas(kw["reply_markup"])[0].endswith(":drop"), name
        assert "попроси повторить там, где шёл разговор" in kw["text"], name
        assert "личка" in kw["text"], name  # карточка показана в личке
        (rec,) = _records(state).values()
        assert rec["back"] is False, name


# ---- кнопки сгоревшей записи ----

def _expired_record(state: Path, *, back: bool = True) -> dict:
    rec = {"id": "abc123", "status": wait_topic.EXPIRED, "chat": CHAT, "thread": THREAD,
           "what": "send_message: @recruiter", "where": "«тема»", "card": "Добрый день! {x} Удобно в четверг.",
           "back": back, "until": time.time(), "at": time.time(), "msg": [-100999, 100]}
    wait_topic._put(state, rec)
    return rec


def _press(state: Path, data: str, *, user: int = USER, msg_id: int = 100, chat_id: int = -100999,
           refused: bool | None = None):
    query = SimpleNamespace(data=data, answer=AsyncMock(), edit_message_text=AsyncMock(),
                            edit_message_reply_markup=AsyncMock(),
                            message=SimpleNamespace(chat_id=chat_id, message_id=msg_id))
    ctx = SimpleNamespace(application=SimpleNamespace(bot_data={"cfg": _cfg(state)}), bot=_fake_bot())
    update = SimpleNamespace(callback_query=query, effective_user=SimpleNamespace(id=user))
    dispatch = AsyncMock(return_value=refused)
    with patch.object(bot_mod, "_dispatch_to_claude", dispatch):
        asyncio.run(wait_topic.on_pick(update, ctx))
    return query, ctx, dispatch


def test_return_runs_turn_in_origin_and_drops_record(tmp_path: Path) -> None:
    _expired_record(tmp_path)
    query, ctx, dispatch = _press(tmp_path, "wtc:abc123:back")
    dispatch.assert_awaited_once()
    update, _ctx, prompt = dispatch.await_args.args
    assert update.message.chat.id == CHAT and update.message.message_thread_id == THREAD
    assert "«Вернуть»" in prompt and "Добрый день! {x} Удобно в четверг." in prompt
    assert "придёт новая карточка" in prompt
    kw = dispatch.await_args.kwargs
    assert kw["from_callback"] is True and kw["unattended"] is False and kw["send_voice_reply"] is False
    assert "возвращено" in query.edit_message_text.await_args.args[0]
    assert query.edit_message_text.await_args.kwargs["reply_markup"] is None
    ctx.bot.send_message.assert_not_awaited()  # бот сам людям ничего не шлёт
    assert _records(tmp_path) == {}
    # Повторное нажатие: запись устарела, кнопки снимаются, хода нет.
    query, _ctx, dispatch = _press(tmp_path, "wtc:abc123:back")
    dispatch.assert_not_awaited()
    query.answer.assert_awaited_once_with("Запись устарела")
    query.edit_message_reply_markup.assert_awaited_once_with(reply_markup=None)


def test_return_refused_keeps_record_and_buttons(tmp_path: Path) -> None:
    # Бот готовится к перезапуску и хода не начал (ревью Codex 17.12.2026):
    # дело не пропадает под строкой «возвращено».
    _expired_record(tmp_path)
    query, ctx, dispatch = _press(tmp_path, "wtc:abc123:back", refused=True)
    dispatch.assert_awaited_once()
    (rec,) = _records(tmp_path).values()
    assert rec["status"] == wait_topic.EXPIRED and rec["msg"] == [-100999, 100]
    kw = ctx.bot.edit_message_text.await_args.kwargs
    assert len(_datas(kw["reply_markup"])) == 2
    _query, _ctx, dispatch = _press(tmp_path, "wtc:abc123:back")
    dispatch.assert_awaited_once()
    assert _records(tmp_path) == {}


def test_unreadable_records_answer_instead_of_spinning(tmp_path: Path) -> None:
    (tmp_path / wait_topic.FILE_NAME).write_text("{битый", encoding="utf-8")
    query, _ctx, dispatch = _press(tmp_path, "wtc:abc123:back")
    dispatch.assert_not_awaited()
    query.answer.assert_awaited_once_with("Записи не читаются, смотри журнал бота", show_alert=True)


def test_unconfirmed_expired_send_keeps_buttons_working(tmp_path: Path) -> None:
    # Ответа Telegram нет, а запись с кнопками могла дойти: нажатие её найдёт.
    err = TimedOut()
    err.__cause__ = httpx.ReadTimeout("x")
    bot = _fake_bot(send=AsyncMock(side_effect=err))
    _run(_cfg(tmp_path, approve_timeout_sec=1, wait_note_sec=30), bot, press=None)
    (rec,) = _records(tmp_path).values()
    assert rec["status"] == wait_topic.EXPIRED and rec["msg"] is None
    _query, _ctx, dispatch = _press(tmp_path, f"wtc:{rec['id']}:back", msg_id=555)
    dispatch.assert_awaited_once()


def test_record_written_before_buttons_shown(tmp_path: Path) -> None:
    seen = []

    async def send(**kw):
        seen.append([r["status"] for r in _records(tmp_path).values()])
        return SimpleNamespace(message_id=100)

    _run(_cfg(tmp_path, approve_timeout_sec=1, wait_note_sec=30), _fake_bot(send=AsyncMock(side_effect=send)),
         press=None)
    assert seen == [[wait_topic.EXPIRED]]


def test_drop_deletes_message(tmp_path: Path) -> None:
    _expired_record(tmp_path)
    query, ctx, dispatch = _press(tmp_path, "wtc:abc123:drop")
    ctx.bot.delete_message.assert_awaited_once_with(chat_id=-100999, message_id=100)
    dispatch.assert_not_awaited()
    assert _records(tmp_path) == {}


def test_press_checks(tmp_path: Path) -> None:
    _expired_record(tmp_path, back=False)
    for kw, data in (({"msg_id": 101}, "wtc:abc123:drop"),      # не то сообщение
                     ({}, "wtc:abc123:back"),                   # «Вернуть» не дано
                     ({}, "wtc:zzz:drop")):                     # записи нет
        query, _ctx, dispatch = _press(tmp_path, data, **kw)
        query.answer.assert_awaited_once_with("Запись устарела")
        dispatch.assert_not_awaited()
    query, ctx, dispatch = _press(tmp_path, "wtc:abc123:drop", user=1)
    query.answer.assert_awaited_once_with("⛔")
    ctx.bot.delete_message.assert_not_awaited()
    assert "abc123" in _records(tmp_path)


# ---- перезапуск бота ----

def test_recovery_turns_waiting_into_expired(tmp_path: Path) -> None:
    rec = _expired_record(tmp_path)
    wait_topic._put(tmp_path, {**rec, "id": "w1", "status": wait_topic.WAITING, "msg": [-100999, 77]})
    bot = _fake_bot()

    async def main() -> None:
        wait_topic.start_recovery(bot, _cfg(tmp_path))
        await wait_topic.drain()
    asyncio.run(main())
    bot.edit_message_text.assert_awaited_once()
    call = bot.edit_message_text.await_args
    assert call.kwargs["message_id"] == 77 and "бот перезапускался, карточка снята" in call.args[0]
    assert _datas(call.kwargs["reply_markup"]) == ["wtc:w1:back", "wtc:w1:drop"]
    recs = _records(tmp_path)
    assert recs["w1"]["status"] == wait_topic.EXPIRED and recs["abc123"]["status"] == wait_topic.EXPIRED


def test_old_records_pruned_on_write(tmp_path: Path) -> None:
    rec = _expired_record(tmp_path)
    wait_topic._put(tmp_path, {**rec, "id": "old", "at": time.time() - wait_topic.KEEP_SEC - 60})
    assert set(_records(tmp_path)) == {"abc123"}


# ---- сбой Telegram не меняет решения ----

def test_telegram_failures_do_not_change_decision(tmp_path: Path) -> None:
    bot = _fake_bot(send=AsyncMock(side_effect=RuntimeError("telegram down")))
    assert _run(_cfg(tmp_path), bot, press="allow", press_after=0.2) == {"decision": "allow"}
    out = _run(_cfg(tmp_path, approve_timeout_sec=1), bot, press=None)
    assert out["decision"] == "deny" and "не ответил" in out["reason"]
    assert _records(tmp_path) == {}
    bot = _fake_bot()
    bot.delete_message.side_effect = RuntimeError("x")
    bot.edit_message_text.side_effect = RuntimeError("y")
    assert _run(_cfg(tmp_path), bot, press="allow", press_after=0.2) == {"decision": "allow"}


def test_unconfirmed_signal_not_resent(tmp_path: Path) -> None:
    err = TimedOut()
    err.__cause__ = httpx.ReadTimeout("x")
    bot = _fake_bot(send=AsyncMock(side_effect=err))
    _run(_cfg(tmp_path), bot, press="allow", press_after=0.2)
    bot.send_message.assert_awaited_once()
    assert _records(tmp_path) == {}


# ---- настройка ----

def test_config_parsing(monkeypatch, tmp_path: Path, capsys) -> None:
    from claude_tg_bot import config
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "1:x")
    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_IDS", str(USER))
    monkeypatch.setenv("CLAUDE_TG_BOT_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("WAIT_CHAT_KEY", "-100999:042")
    monkeypatch.delenv("WAIT_NOTE_SEC", raising=False)
    with patch.object(config, "load_dotenv"):
        cfg = config.load_config(skip_hook_validation=True)
    assert (cfg.wait_chat_key, cfg.wait_note_sec) == ("-100999:42", 180)
    monkeypatch.setenv("WAIT_CHAT_KEY", "тема")
    monkeypatch.setenv("WAIT_NOTE_SEC", "60")
    with patch.object(config, "load_dotenv"):
        cfg = config.load_config(skip_hook_validation=True)
    assert (cfg.wait_chat_key, cfg.wait_note_sec) == ("", 60)
    assert "WAIT_CHAT_KEY" in capsys.readouterr().err


@pytest.fixture(autouse=True)
def _no_leftover_tasks():
    yield
    assert all(t.done() for t in wait_topic._TASKS)
    wait_topic._TASKS.clear()
