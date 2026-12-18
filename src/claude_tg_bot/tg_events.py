"""Пробуждения по событиям (POST /event) (перенесено из bot.py, шаг 11 разбиения 2)."""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from pathlib import Path
from typing import Any, Awaitable, Callable

from telegram.ext import Application, ContextTypes

from . import events
from .skills.news_digest import core as news
from .claude_runner import SessionStore
from .config import Config
from .i18n import _
from .limits import clock
from .replies import is_unconfirmed

# Тот же журнал, что у bot.py: имена в журнале не меняются.
log = logging.getLogger("claude_tg_bot.bot")


def _make_event_wake(app: Application) -> Callable[..., Awaitable[None]]:
    """Wake-фабрика для POST /event {"wake": true} и для пробуждений после рестарта."""
    cfg: Config = app.bot_data["cfg"]

    async def _event_wake(
        chat_id: int, thread_id: int | None, prompt: str, fresh: bool = False,
        untrusted: bool = False, silent: bool = False, event_id: str | None = None,
    ) -> None:
        if untrusted:
            # Текст события в ограждении: ран идёт свежей своей сессией, и её
            # первое сообщение иначе закрепило бы память за заказчиком из
            # чужого письма (ограждённое роутер Свода не считает).
            prompt = _(_b.UNTRUSTED_PROMPT_NOTE) + news.fence(prompt)
        store = events.event_dir(cfg.state_dir)
        seen = {"started": False, "expired": False}

        def run_started() -> None:
            # До подачи промпта: после рестарта такое событие не повторяется.
            # Пометка не записалась: файл остаётся принятым и держит ключ от
            # повтора отправителя; повтор после аварии посреди этого рана
            # возможен, это сбой диска, в журнал (ревью Codex 22.10.2026).
            seen["started"] = True
            if not _event_mark(store, event_id, status="started", started_at=time.time()):
                log.error("event %s: started mark failed, a crash now would repeat the run", event_id)

        def still_live() -> bool:
            # Срок проверяется и под замком темы: событие могло ждать чужой ран.
            rec = events.load(store, event_id)
            seen["expired"] = rec is not None and events.expired(rec)
            return not seen["expired"]

        # handle_event запускает пробуждение отдельной задачей, флаг живёт в её
        # копии контекста; reset нужен, только если позвать без своей задачи.
        token = _b._SILENT_RUN.set(silent)
        outcome = None
        ref = _event_ref(store, event_id, silent)
        try:
            update = _b._synthetic_update(app.bot, chat_id, thread_id)
            ctx = ContextTypes.DEFAULT_TYPE(application=app)
            # Событие уже принято (200): ожидание перезапуска его не отклоняет.
            refused = await _b._dispatch_to_claude(
                update, ctx, prompt, send_voice_reply=False, unattended=True, fresh=fresh,
                untrusted=untrusted, admitted=True,
                on_run_start=run_started if event_id else None,
                still_wanted=still_live if event_id else None, deferred=event_id is not None,
                event_ref=ref,
            )
            # Отказ остановкой до старта: файл остаётся принятым, после
            # рестарта пробуждение уйдёт само. Иначе событие отработано, в
            # том числе пропуском по лимиту или переносом в /at (один владелец).
            # Остановка бота до старта процесса тоже ждёт рестарта: run_claude
            # тогда отвечает «отменено», а не отказом (ревью 22.10.2026).
            stopped = not seen["started"] and bool(app.bot_data.get("stopping"))
            if not (refused is True and not seen["started"]) and not stopped:
                outcome = ("ran" if seen["started"] else "expired" if seen["expired"] else "not started")
            if ref is not None and ref.get("crashed"):
                # Ран упал исключением до старта процесса: о сбое уже сказал сам
                # путь рана (в тему и в личку), второй строки не нужно.
                outcome = "error"
        except Exception:
            log.exception("event wake failed chat=%s", chat_id)
            outcome = "error"
        finally:
            _b._SILENT_RUN.reset(token)
        noted = False
        if event_id and outcome:
            if outcome == "expired":
                log.warning("event %s expired while waiting, not started", event_id)
                noted = await _event_expired_note(app, events.load(store, event_id))
            _event_mark(store, event_id, status="done", outcome=outcome, done_at=time.time())
        key = f"{chat_id}:{thread_id}" if thread_id is not None else str(chat_id)
        if outcome not in ("not started", "expired", "error") or (ref is not None and ref.get("crashed")):
            return
        what = (events.load(store, event_id) or {}).get("title") or "?"
        why = {"not started": _("лимит или отказ, перенос назван в теме"),
               "expired": _("срок вышел"), "error": _("сбой")}[outcome]
        # Сбой после старта (ран отработал, упала отправка ответа): «не
        # запустилось» было бы неправдой и звало бы повторить сделанное.
        line = (_("«{what}» запустилось, но оборвалось сбоем бота; что успело сделаться, видно по журналу")
                if outcome == "error" and seen["started"] else
                _("«{what}» не запустилось ({why}), подробности в теме")).format(what=what, why=why)
        if _b._is_background(cfg, key):
            # Фоновая тема (мастерская, отклики) заглушена: что наряд не
            # запустился (лимит, срок, сбой), Иван узнаёт в личке (проект
            # Домового 22.10.2026; отклики с 27.11.2026). Строка «устарело» уже
            # ушла в личку: второй о том же не нужно. Звук по тишине события.
            if not noted:
                with contextlib.suppress(Exception):
                    await app.bot.send_message(cfg.primary_chat_id, f"{_b._background_head(cfg, key)}: {line}",
                                               disable_notification=silent)
        elif outcome != "expired":
            # Обычная тема: о сроке в личку уже сказал _event_expired_note.
            await _topic_note(app, chat_id, thread_id, line, silent)

    return _event_wake


def _event_mark(store: Path, event_id: str | None, **fields: Any) -> bool:
    if not event_id:
        return True
    try:
        return events.update(store, event_id, **fields) is not None
    except (OSError, ValueError):
        log.exception("event store update failed id=%s", event_id)
        return False


def _event_ref(store: Path, event_id: str | None, silent: bool) -> dict | None:
    """Что событие передаёт отложенному запуску при лимите: сам id (после
    рестарта событие с заданием /at не будится второй раз), срок и тишину
    (ревью Codex 22.10.2026)."""
    if not event_id:
        return None
    rec = events.load(store, event_id)
    # poruch только истиной: задание /at без поля идёт обычным фоном.
    # poruch: ран строки поручения Домового (events.is_poruch). Задание /at при
    # переносе лимитом её не несёт: оно теряет fresh и продолжило бы прежнюю
    # сессию темы (ревью Codex 27.11.2026); такой ран получает отказ, как фон.
    return {"event_id": event_id, "expires_at": rec.get("expires_at") if rec else None, "silent": silent,
            "poruch": True if events.is_poruch(rec) else None}


def _event_show_target(app: Application, rec: dict) -> tuple[int, int | None, str]:
    """Куда сказать о событии: в его чат, а для фоновой темы (мастерская,
    отклики) в личку с её подписью."""
    cfg: Config = app.bot_data["cfg"]
    key = f"{rec['chat_id']}:{rec['thread_id']}" if rec.get("thread_id") is not None else str(rec["chat_id"])
    if _b._is_background(cfg, key):
        return cfg.primary_chat_id, None, _b._background_head(cfg, key) + ": "
    return rec["chat_id"], rec.get("thread_id"), ""


async def _topic_note(app: Application, chat_id: int, thread_id: int | None, text: str,
                      silent: bool) -> None:
    """Запуск без Ивана в теме, которая не личка и не фоновая, не состоялся или
    кончился сбоем: тема говорит об этом у себя, а Иван туда может не зайти.
    Короткая строка в личку с именем темы (решение Ивана 30.11.2026). У лички и
    фоновых тем свой путь, здесь для них ничего не делается."""
    cfg: Config = app.bot_data["cfg"]
    primary = getattr(cfg, "primary_chat_id", None)
    key = f"{chat_id}:{thread_id}" if thread_id is not None else str(chat_id)
    if primary is None or chat_id == primary or _b._is_background(cfg, key):
        return
    # Внутри тихого рана обёртка бота глушит любую отправку: звук задаётся здесь.
    token = _b._SILENT_RUN.set(silent)
    try:
        names: SessionStore | None = app.bot_data.get("topic_names")
        name = names.get(key) if names is not None else None
        head = _("Тема «{name}»").format(name=name) if name else _("Тема {key}").format(key=key)
        await app.bot.send_message(primary, f"{head}: {text}", disable_notification=silent)
    except Exception:
        # Зовётся из путей сбоя: своя ошибка не должна их оборвать.
        log.exception("topic note to primary failed chat=%s", key)
    finally:
        _b._SILENT_RUN.reset(token)


async def _event_expired_note(app: Application, rec: dict | None) -> bool:
    """Строка в чат: пробуждение устарело, не дождавшись очереди или рестарта.
    Всегда без звука. True: строка ушла. Для обычной темы ещё строка в личку."""
    if not rec:
        return False
    await _topic_note(app, rec["chat_id"], rec.get("thread_id"), _(
        "«{title}» устарело в очереди и не запускалось, подробности в теме").format(
            title=rec.get("title")), True)
    try:
        chat_id, thread_id, head = _event_show_target(app, rec)
        await app.bot.send_message(
            chat_id, head + _("⌛ Пробуждение «{source}: {title}» устарело, пока ждало очереди или "
                              "перезапуска, и не запускалось.").format(
                source=rec.get("source"), title=rec.get("title")),
            message_thread_id=thread_id, disable_notification=True)
        return True
    except Exception as e:
        # Неподтверждённая строка обычно доходит: второй (в личку мастерской) не нужно.
        return is_unconfirmed(e)


async def _events_resume(app: Application) -> None:
    """После рестарта: непринятые к старту пробуждения будятся с пометкой,
    сколько ждали; прерванные посреди рана не повторяются, а называются в
    чате; просроченные выбрасываются со строкой в чат; перенесённые лимитом
    в /at остаются заданию (ревью Codex 22.10.2026). Каждая запись отдельно:
    испорченная не мешает остальным."""
    cfg: Config = app.bot_data["cfg"]
    store = events.event_dir(cfg.state_dir)
    try:
        wake, interrupted, stale = await asyncio.to_thread(events.startup, store, None,
                                                           app.bot_data.get("boot_id"))
    except Exception:
        log.exception("event store scan failed")
        return
    deferred: set[str] = set()
    at_store: SessionStore | None = app.bot_data.get("at_jobs")
    for entry in list((at_store.data if at_store is not None else {}).values()):
        with contextlib.suppress(Exception):
            deferred.add(str(json.loads(entry["v"]).get("event_id") or ""))
    now = time.time()
    wake_fn = app.bot_data.get("event_wake")
    tasks_set: set[asyncio.Task] = app.bot_data.setdefault("event_wake_tasks", set())
    for kind, rec in [("stale", r) for r in stale] + [("cut", r) for r in interrupted] + [("wake", r) for r in wake]:
        try:
            eid = rec["id"]
            if rec["id"] in deferred:
                _event_mark(store, eid, status="done", outcome="deferred", done_at=now)
            elif kind == "stale":
                log.warning("event %s (%s: %s) expired while the bot was down, dropped",
                            eid, rec.get("source"), rec.get("title"))
                await _event_expired_note(app, rec)
                _event_mark(store, eid, status="done", outcome="expired", done_at=now)
            elif kind == "cut":
                log.warning("event %s interrupted by restart mid-run, not repeated", eid)
                when = clock(float(rec.get("accepted_at") or now))
                show_chat, show_thread, head = _event_show_target(app, rec)
                try:
                    await app.bot.send_message(
                        show_chat, head + _("⚠️ Пробуждение «{source}: {title}» (получено в {when}) оборвал "
                                            "перезапуск бота посреди рана. Повторять не стал: что успело "
                                            "сделаться, видно по журналу и чату.").format(
                            source=rec.get("source"), title=rec.get("title"), when=when),
                        message_thread_id=show_thread, disable_notification=rec.get("silent") is True)
                except Exception as e:
                    if not is_unconfirmed(e):
                        raise
                    # Строка обычно доходит: пометка ставится, при следующем старте не повторится.
                    log.warning("event %s: interrupted note unconfirmed by Telegram, not repeated", eid)
                await _topic_note(app, rec["chat_id"], rec.get("thread_id"), _(
                    "«{title}» оборвал перезапуск бота посреди рана, подробности в теме").format(
                        title=rec.get("title")), rec.get("silent") is True)
                # Пометка после доставки: не дошло, скажет при следующем старте.
                _event_mark(store, eid, status="done", outcome="interrupted", done_at=now)
            elif wake_fn is not None:
                fresh, untrusted, silent = events.resume_flags(rec, now)
                accepted = float(rec["accepted_at"])
                note = _("(Событие получено в {when}, ждало {minutes} мин: бот перезапускался.)\n\n").format(
                    when=clock(accepted), minutes=int((now - accepted) // 60))
                log.warning("event %s resumed after restart (untrusted=%s fresh=%s)", eid, untrusted, fresh)
                # Учёт как у принятого события: перезапуск по заявке его дождётся.
                app.bot_data["admitted_events"] = app.bot_data.get("admitted_events", 0) + 1
                task = asyncio.create_task(wake_fn(
                    rec["chat_id"], rec.get("thread_id"), note + str(rec.get("prompt") or ""),
                    fresh, untrusted=untrusted, silent=silent, event_id=eid))
                tasks_set.add(task)
                task.add_done_callback(tasks_set.discard)

                def _release(_t: asyncio.Task) -> None:
                    app.bot_data["admitted_events"] -= 1

                task.add_done_callback(_release)
        except Exception:
            log.exception("event %s resume failed", rec.get("id"))


# В конце: bot импортирует этот модуль при своей загрузке. Имена bot и
# патчимые тестами на bot зовутся как _b.X, чтобы patch.object(bot, ...) работал.
from . import bot as _b  # noqa: E402
