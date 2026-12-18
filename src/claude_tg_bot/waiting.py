"""«Где я нужен» (/needed): что ждёт Ивана, по важности, строкой на каждое.

Поручение 01.12.2026 (идея из клуба: при многих сессиях не терять нить).
Это не доска задач (от неё Иван отказался 29.10.2026): список собирается при
вызове из того, что бот уже держит, и ничего не хранит.

Порядок важности: ✋ карточки одобрения (агент стоит, у карточки срок),
⏳ «Висит» (срочное из файла помощника), ❓ вопросы с кнопками,
🖥 фоновые сессии ПК, ждущие ответа, 📌 отложено в приложение, 🕓 «Ждёт тебя»
(файл помощника `zhdet.md` рядом с файлом срочного: слово Ивана или чужой ответ
без срока; слова Ивана 03.12.2026 «у нас есть списки, которых я не вижу»).
Внутри раздела раньше то, что сгорит раньше или ждёт дольше.
"""
from __future__ import annotations

import asyncio
import html
import importlib
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable

from . import hangs, tg_api
from .approval import origin_chat_key
from .config import local_zone
from .i18n import _
from .limits import clock
from .outbound import _esc
from .replies import clip_line, utf16_len
from .tg_cards import ASK_TTL_SEC

try:  # личная очередь «в приложение», в открытую копию не входит (как в tg_deals.py)
    app_launch = importlib.import_module(f"{__package__}.app_launch")
except ModuleNotFoundError as e:
    if e.name != f"{__package__}.app_launch":
        raise
    app_launch = None

# Ответ одним сообщением: строк не больше, остальное числом.
MAX_LINES = 40
LINE_CAP = 90

Entry = tuple[int, float, str]  # (ранг, ключ порядка, HTML строки)
Names = Callable[[str], "str | None"]


def _cut(text: Any, limit: int = LINE_CAP) -> str:
    return clip_line(text, limit)


def _link(chat_id: Any, msg_id: Any) -> str:
    """Ссылка на сообщение супергруппы; у лички ссылок на сообщения нет."""
    if not isinstance(msg_id, int) or not str(chat_id).startswith("-100"):
        return ""
    return f"https://t.me/c/{str(chat_id).removeprefix('-100')}/{msg_id}"


def _where(chat_id: Any, thread_id: Any, names: Names, msg_id: Any = None) -> str:
    """«в теме „имя“» или «в личке», ссылкой на сообщение, если она есть."""
    if thread_id is not None and isinstance(chat_id, int):
        name = names(origin_chat_key(chat_id, thread_id)) or _("тема {n}").format(n=thread_id)
        label = "«" + _esc(_cut(name, 40)) + "»"
    elif isinstance(chat_id, int) and chat_id < 0:
        label = _esc(_cut(names(str(chat_id)) or _("группа"), 40))
    else:
        label = _("личка")
    url = _link(chat_id, msg_id)
    return f'<a href="{html.escape(url, quote=True)}">{label}</a>' if url else label


def _what(tool_name: str, tool_input: Any) -> str:
    """Коротко, что просит карточка."""
    data = tool_input if isinstance(tool_input, dict) else {}
    if tool_name == "Bash":
        first = (str(data.get("command") or "").strip().splitlines() or [""])[0]
        return f"Bash: {first}" if first else "Bash"
    for key in ("file_path", "notebook_path", "url", "to", "chat_id"):
        if data.get(key):
            return f"{tool_name.rsplit('__', 1)[-1]}: {data[key]}"
    return tool_name.rsplit("__", 1)[-1]


def card_what(p: Any) -> str:
    """Коротко, что просит карточка одобрения (Pending): /needed и тема «Ждёт меня»."""
    return ("⚠️ " + _("заказчик") + ": " if getattr(p, "client", False) else "") + _what(p.tool_name, p.tool_input)


def approval_entries(items: Iterable[Any], names: Names) -> list[Entry]:
    out = []
    for p in items:
        what = card_what(p)
        dl = float(getattr(p, "deadline", 0) or 0)
        until = " · " + _("сгорит в {t}").format(t=clock(dl)) if dl else ""
        where = _where(p.target_chat_id, p.target_thread_id, names, p.telegram_message_id)
        out.append((0, dl or float("inf"), f"✋ {_esc(_cut(what))} · {where}{until}"))
    return out


def hang_entries(lines: list[str]) -> list[Entry]:
    return [(1, float(i), _esc(_cut(line, LINE_CAP + 20))) for i, line in enumerate(lines)]


def ask_entries(ask_options: dict, names: Names, now: float) -> list[Entry]:
    """Карточки вопросов: по одной строке на карточку (в реестре по варианту)."""
    cards: dict[Any, dict] = {}
    for v in ask_options.values():
        if not isinstance(v, dict) or float(v.get("at") or 0) <= now - ASK_TTL_SEC:
            continue
        cards.setdefault(v.get("card"), v)
    out = []
    for v in cards.values():
        msg = v.get("msg") or (None, None, None)
        chat_id, msg_id, thread_id = (list(msg) + [None, None, None])[:3]
        if chat_id is None:
            key = str(v.get("chat_key", ""))
            chat_s, _sep, thread_s = key.partition(":")
            chat_id = int(chat_s) if chat_s.lstrip("-").isdigit() else None
            thread_id = int(thread_s) if thread_s.isdigit() else None
        at = float(v.get("at") or 0)
        out.append((2, at, f"❓ {_esc(_cut(v.get('question', '')))} · {_where(chat_id, thread_id, names, msg_id)}"
                    f" · {_('с {t}').format(t=clock(at))}"))
    return out


_CLOSED = (app_launch.DONE, app_launch.DROPPED) if app_launch else ()


def session_entries(rows: list[dict] | None, records: list[dict]) -> list[Entry]:
    """Фоновые сессии ПК, которые ждут Ивана: state blocked или непустое
    waitingFor (вопрос о разрешении). Не показываются: сессии закрытых записей
    очереди и разборов «Подробнее» под новостью (по номеру и имени; Иван
    16.12.2026: нажатие под новостью нигде ничего не заводит), старшие из одноимённых (задачу продолжила
    новая, как app_launch._current), запущенные мимо бота без процесса."""
    if rows is None:
        return [(3, 0.0, "🖥 " + _("фоновые сессии ПК: claude не ответил, не проверено"))]
    hidden = [r for r in records if r.get("status") in _CLOSED or app_launch.is_news(r)]
    closed_ids = {str(r.get("bg_id")) for r in hidden if r.get("bg_id")}
    closed_names = {str(r.get("name")) for r in hidden if r.get("name")}
    known = {str(r.get("bg_id")) for r in records if r.get("bg_id")} | {
        str(r.get("name")) for r in records if r.get("name")}
    urls = {str(r.get("bg_id")): r.get("url") for r in records if r.get("bg_id") and r.get("url")}
    newest: dict[str, dict] = {}
    for r in rows:
        if not isinstance(r, dict):
            continue
        rid, name = str(r.get("id") or ""), str(r.get("name") or "")
        if r.get("state") != "blocked" and not r.get("waitingFor"):
            continue
        if rid in closed_ids or name in closed_names:
            continue
        if rid not in known and name not in known and not r.get("pid"):
            continue
        key = name or rid
        if key not in newest or app_launch._num(r.get("startedAt")) > app_launch._num(newest[key].get("startedAt")):
            newest[key] = r
    out = []
    for r in newest.values():
        label = _esc(_cut(r.get("name") or r.get("id", ""), 70))
        url = urls.get(str(r.get("id")))
        if url:
            label = f'<a href="{html.escape(url, quote=True)}">{label}</a>'
        why = ""
        if r.get("waitingFor"):
            wf = str(r["waitingFor"])
            why = " · " + (_("ждёт разрешения") if "permission" in wf else _esc(_cut(wf, 40)))
        out.append((3, app_launch._num(r.get("startedAt")) / 1000,
                    f"🖥 {label} · {_esc(app_launch.dir_name(str(r.get('cwd', ''))))}{why}"))
    return out


def queue_entries(records: list[dict]) -> list[Entry]:
    out = []
    for r in records:
        if r.get("status") != app_launch.WAITING:
            continue
        at = float(r.get("created") or 0)
        place = _("ПК") if r.get("where") == "pc" else _("мак")
        out.append((4, at, f"📌 {_esc(_cut(r.get('title', ''), 70))} · {place} · {_('с {t}').format(t=clock(at))}"))
    return out


ZHDET_NAME = "zhdet.md"
HEADING = float("-inf")  # ключ строки-заголовка раздела: в счёт «где нужен» не входит
_ZHDET_LINE = re.compile(r"^- (\d{4})-(\d\d)-(\d\d)\s*\|\s*([^|]+?)\s*(?:\|.*)?$")


def zhdet_entries(path: Path) -> list[Entry]:
    """«Ждёт тебя» помощника: строка `- ГГГГ-ММ-ДД | что ждёт | …` на запись,
    старшие сверху; заголовком дата последней правки файла, чтобы было видно,
    насколько он свеж. Файла нет: пусто; не читается: строка «не прочитался»."""
    try:
        text = path.read_text(encoding="utf-8")
        mtime = path.stat().st_mtime
    except FileNotFoundError:
        return []
    except (OSError, UnicodeDecodeError):
        return [(5, -1.0, "🕓 " + _("«Ждёт тебя» помощника не прочитался"))]
    out: list[Entry] = []
    for line in text.splitlines():
        m = _ZHDET_LINE.match(line.strip())
        if not m:
            continue
        y, mo, d, what = m.groups()
        out.append((5, float(y + mo + d), f"🕓 {_esc(_cut(what, LINE_CAP + 30))} · {_('с {t}').format(t=f'{d}.{mo}')}"))
    if out:
        when = datetime.fromtimestamp(mtime, local_zone()).strftime("%d.%m %H:%M")
        out.append((5, HEADING, "🕓 " + _("<b>Ждёт тебя</b> ({n}), файл помощника правлен {t}:").format(n=len(out), t=when)))
    return out


def render(entries: list[Entry]) -> str:
    """Одно сообщение не длиннее предела Telegram: лишнее уходит в «и ещё N»."""
    if not entries:
        return _("Сейчас тебя никто не ждёт.")
    entries = sorted(entries, key=lambda e: (e[0], e[1]))
    head = _("<b>Где ты нужен</b> ({n}), важное сверху:").format(
        n=sum(1 for e in entries if e[1] != HEADING))
    shown = min(len(entries), MAX_LINES)
    while True:
        # Заголовок раздела последней строкой без пунктов под ним не оставлять.
        while shown and entries[shown - 1][1] == HEADING:
            shown -= 1
        lines = [e[2] for e in entries[:shown]]
        rest = sum(1 for e in entries[shown:] if e[1] != HEADING)
        if rest:
            lines.append(_("и ещё {n}").format(n=rest))
        text = head + "\n" + "\n".join(lines)
        if utf16_len(text) <= tg_api.TEXT_LIMIT or shown == 0:
            return text
        shown -= 1


def _pc_sessions(cfg: Any) -> list[dict] | None:
    return app_launch.sessions(cfg.claude_bin, app_launch.launch_env())


async def collect(bot_data: dict, cfg: Any, *, now: float | None = None,
                  pc_sessions: Callable[[Any], "list[dict] | None"] = _pc_sessions) -> str:
    """Текст ответа /needed. Каждый источник читается сам по себе: сбой одного
    даёт строку «не проверено», а не пустой список."""
    now = time.time() if now is None else now
    store = bot_data.get("topic_names")
    names: Names = (lambda key: store.get(key)) if store is not None else (lambda key: None)
    entries: list[Entry] = []
    registry = bot_data.get("registry")
    if registry is not None:
        entries += approval_entries(registry.pending(), names)
    if getattr(cfg, "hangs_file", None):
        entries += hang_entries(hangs.hang_lines(Path(cfg.hangs_file), datetime.now(local_zone()).date()))
        entries += zhdet_entries(Path(cfg.hangs_file).with_name(ZHDET_NAME))
    entries += ask_entries(bot_data.get("ask_options") or {}, names, now)
    if app_launch is None:  # без очереди «в приложение» нет ни её, ни фоновых сессий ПК
        return render(entries)
    try:
        data = app_launch.read_store(cfg.state_dir)
        records = [r for r in app_launch._items(data).values() if isinstance(r, dict)]
    except Exception:
        records = []
        entries.append((4, 0.0, "📌 " + _("очередь «в приложение» не прочиталась")))
    try:
        rows = await asyncio.to_thread(pc_sessions, cfg)
    except Exception:
        rows = None
    entries += session_entries(rows, records)
    entries += queue_entries(records)
    return render(entries)
