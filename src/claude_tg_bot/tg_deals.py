"""Кнопки подборки новостей в Telegram (перенесено из bot.py, шаг 4 разбиения). Дела утреннего
плана, жившие здесь же, убраны 03.12.2026; от них осталась тихая кнопка on_removed_pick."""
from __future__ import annotations

import asyncio
import contextlib
import importlib
import logging
from datetime import datetime

from telegram import LinkPreviewOptions, Update
from telegram.ext import ContextTypes

from . import buttons
try:  # личная очередь «в приложение», в открытую копию не входит (как tg_app_launch в bot.py)
    # import_module, а не «from . import»: та без модуля даёт ImportError без имени модуля.
    app_launch = importlib.import_module(f"{__package__}.app_launch")
except ModuleNotFoundError as e:
    if e.name != f"{__package__}.app_launch":
        raise
    app_launch = None
from .config import Config, now_local
from .i18n import _
from .skills.news_digest import core as news

# Тот же журнал, что у bot.py: имена в журнале не меняются.
log = logging.getLogger("claude_tg_bot.bot")


# ---- Старые кнопки убранных механизмов ----

async def on_removed_pick(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Дела утреннего плана (🧵), карточка плана и выбор сессии `/resume`
    убраны 03.12.2026 (решение Ивана): их кнопка на старом сообщении отвечает
    тихим отказом и снимает свои кнопки."""
    cfg: Config = ctx.application.bot_data["cfg"]
    query = update.callback_query
    if query is None or not _b._is_allowed(cfg, update):
        return
    deal = (query.data or "").startswith("deal:")
    await _b._answer_quietly(query, _("Дела утра убраны: ответь на вопрос словами") if deal
                             else _("Эта кнопка больше не работает"))
    await buttons.strip_buttons(query)


# ---- Утренняя подборка новостей (skills/news_digest) ----

async def on_news_pick(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Кнопка пункта подборки «🔍 Подробнее» (до 16.12.2026 «🛠 В работу»): сессия разбора в приложении.
    «📌 В список», «✖ Мимо» и «↩ Вернуть» убраны 03.12.2026 (решение Ивана):
    на старых сообщениях они отвечают отказом, отзыв не пишут, а пункт
    перерисовывают с одной «Подробнее». Пункт берётся
    из выпуска на диске: подборку шлёт таймер, а кнопку жмут и после рестарта
    бота. Ставить что-то по кнопке нельзя (решение Ивана 08.10.2026): только
    ответом на пункт, через агента темы."""
    cfg: Config = ctx.application.bot_data["cfg"]
    query = update.callback_query
    if query is None:
        return
    user = update.effective_user
    if user is None or user.id not in cfg.allowed_user_ids:
        return
    base = news.news_dir(cfg.state_dir)
    parsed = news.parse_callback(query.data or "")
    item = news.load_item(base, parsed[0], parsed[1]) if parsed else None
    if parsed is None or item is None:
        await _b._answer_quietly(query, _("Кнопка от старого выпуска, она больше не работает"))
        return
    digest_id, _unused, action = parsed
    if action != "w":
        # Отзыв не пишется; пункт перерисовывается с одной «Подробнее»: свёрнутый
        # «Мимо» иначе остался бы без кнопки навсегда (ревью 03.12).
        await _b._answer_quietly(query, _("Эта кнопка больше не работает: осталась только «Подробнее»"))
        await _news_edit(query, item, digest_id, "open")
        return
    if app_launch is None:
        # Открытая копия без запуска сессий: делу некуда уйти.
        await _b._answer_quietly(query, _("Запуск сессий в приложении в этой сборке недоступен"),
                                 show_alert=True)
        return
    await _news_to_app(query, cfg, ctx, digest_id, item, now_local())


async def _news_edit(query, item, digest_id: str, view: str, where: str = "") -> None:
    markup = buttons.markup(news.item_buttons(item, digest_id, view))
    try:
        await query.edit_message_text(
            news.render_item(item, view, where), parse_mode="HTML", reply_markup=markup,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )
    except Exception:
        log.debug("news item edit failed (ignored)", exc_info=True)


async def _news_to_app(query, cfg: Config, ctx: ContextTypes.DEFAULT_TYPE,
                       digest_id: str, item, now: datetime) -> None:
    """«🔍 Подробнее»: сессия разбора в приложении Claude на ПК (решение Ивана
    03.12.2026, вместо темы задачи), запись очереди «в приложение» без
    карточки (`add_once`), под пунктом ссылка на сессию. Запись привязана к
    пункту: повторное нажатие даёт ту же сессию, пока идёт запуск, «запускаю»."""
    bd = ctx.application.bot_data
    if bd.get("draining") or bd.get("stopping"):
        await _b._answer_quietly(query, _("♻️ бот готовится к перезапуску: нажми через пару минут"),
                                 show_alert=True)
        return
    try:
        rec = app_launch.new_record(where="pc", cwd=app_launch.allowed_dirs()["src"], model="opus",
                                    effort="high", title=item.task or item.title,
                                    prompt=news.app_prompt(item))
    except app_launch.Refused as e:
        await _b._answer_quietly(query, str(e)[:190], show_alert=True)
        return
    # Запуск это работа для перезапуска: он дождётся ссылки. Без await после проверки.
    bd["active_work"] = bd.get("active_work", 0) + 1
    try:
        await _news_to_app_admitted(query, cfg, digest_id, item, now, rec)
    finally:
        bd["active_work"] -= 1


async def _news_to_app_admitted(query, cfg: Config, digest_id: str, item, now: datetime, rec: dict) -> None:
    source = f"{app_launch.NEWS_SOURCE}{digest_id}:{item.n}"
    try:
        rec, created = await asyncio.to_thread(app_launch.add_once, cfg.state_dir, rec, source)
    except (OSError, ValueError) as e:
        log.error("app queue unreadable: %s", e)
        await _b._answer_quietly(query, _("Список «в приложение» не читается, см. журнал бота"), show_alert=True)
        return
    status = rec.get("status")
    if not created and status == app_launch.STARTING and not app_launch._stale(rec):
        await _b._answer_quietly(query, _("Сессия по этому пункту уже запускается"))
        return
    if not created and status != app_launch.WAITING and status != app_launch.STARTING:
        await _b._answer_quietly(query, _("Сессия по этому пункту уже запущена") if status == app_launch.LAUNCHED
                                 else _("Сессия по этому пункту уже была"))
        if rec.get("url"):
            await _news_edit(query, item, digest_id, "work", rec["url"])
        return
    await _b._answer_quietly(query, _("Запускаю сессию на ПК"))
    await _news_edit(query, item, digest_id, "starting")
    try:
        rec = await asyncio.to_thread(app_launch.launch, cfg, rec["id"])
    except Exception as e:
        try:
            cur = await asyncio.to_thread(app_launch.get, cfg.state_dir, rec["id"])
        except Exception:
            cur = {}
        if cur.get("status") in (app_launch.STARTING, app_launch.LAUNCHED):
            # Запуск ведёт другое нажатие (или команда агента): под пунктом
            # осталась «В работу», нажатие покажет ссылку.
            return
        if isinstance(e, app_launch.Refused):
            note = str(e)
        else:
            log.exception("news app launch failed")
            note = _("см. журнал бота")
        # Иван жмёт снова под пунктом: ждущая запись была бы лишней
        # (ревью 03.12, находка 3). Снятую add_once не находит.
        with contextlib.suppress(Exception):
            await asyncio.to_thread(app_launch.set_status, cfg.state_dir, rec["id"], app_launch.DROPPED,
                                    expect=(app_launch.WAITING,))
        await _news_edit(query, item, digest_id, "open")
        msg = query.message
        if msg is not None:
            with contextlib.suppress(Exception):
                await msg.reply_text(_("Сессия не запустилась: {note}. Нажми «Подробнее» ещё раз.").format(note=note),
                                     disable_notification=True)
        return
    try:
        news.append_feedback(news.news_dir(cfg.state_dir), digest_id, item, "w", now)
    except OSError as e:
        log.warning("news feedback write failed: %s", e)
    where = rec.get("url") or _("сессия «{name}» на ПК, ссылку не нашёл: ищи её в приложении").format(
        name=rec.get("name", ""))
    await _news_edit(query, item, digest_id, "work", where)


# В конце: bot импортирует этот модуль при своей загрузке. Имена bot и
# патчимые тестами на bot зовутся как _b.X, чтобы patch.object(bot, ...) работал.
from . import bot as _b  # noqa: E402
