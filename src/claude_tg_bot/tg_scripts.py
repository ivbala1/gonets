"""Команды-программы из настройки: `/имя [слова]` запускает программу из файла
`SCRIPT_COMMANDS_FILE` (.env) и присылает её вывод, без модели и без лимита
подписки. Просьба Ивана 10.12.2026: видеть с телефона показания комнатного
терморекордера и график (первая команда `/termo`).

Файл, JSON: `{"termo": {"argv": ["python3", "-I", "/путь/tr73u_plot.py", "--png", "{png}"],
"help": "комната: температура и график", "timeout": 60}}`. Слова после команды
дописываются в конец argv отдельными аргументами, без оболочки. `{png}` в argv
заменяется путём временного файла: если программа его записала, ответ идёт
картинкой, а вывод подписью к ней. Код выхода не 0: ответ с хвостом ошибки.
Пустая настройка: команд нет, остальное не меняется. Правка файла действует
после перезапуска бота.
"""
from __future__ import annotations

import asyncio
import dataclasses
import logging
import os
import re
import tempfile

from telegram import Update
from telegram.ext import ContextTypes

from . import jsonstore, paths, procs
from .config import Config, agent_env
from .i18n import _
from .replies import split_for_telegram, utf16_len
from .tg_api import TEXT_LIMIT

log = logging.getLogger("claude_tg_bot.bot")

NAME_RE = re.compile(r"^[a-z0-9_]{1,32}$")  # имя команды, как требует Telegram
CAPTION_LIMIT = 1024  # подпись к картинке, UTF-16
DEFAULT_TIMEOUT = 60
MAX_TIMEOUT = 600
ERR_TAIL = 800


@dataclasses.dataclass(frozen=True)
class ScriptCommand:
    name: str
    argv: tuple[str, ...]
    help: str
    timeout: float


def load_commands(path_text: str, reserved: set[str]) -> dict[str, ScriptCommand]:
    """Команды из файла; непригодная запись пропускается с предупреждением в журнал."""
    if not path_text.strip():
        return {}
    path = paths.env_path("SCRIPT_COMMANDS_FILE", path_text.strip())
    data = jsonstore.read_json(path, None, keep_corrupt=False)
    if not isinstance(data, dict):
        log.warning("SCRIPT_COMMANDS_FILE %s: нет файла или не словарь JSON, команд нет", path)
        return {}
    out: dict[str, ScriptCommand] = {}
    for name, spec in data.items():
        argv = spec.get("argv") if isinstance(spec, dict) else None
        timeout = spec.get("timeout", DEFAULT_TIMEOUT) if isinstance(spec, dict) else None
        if (not isinstance(name, str) or not NAME_RE.match(name) or name in reserved
                or not isinstance(argv, list) or not argv or not all(isinstance(a, str) and a for a in argv)
                or isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 0 < timeout <= MAX_TIMEOUT):
            log.warning("SCRIPT_COMMANDS_FILE %s: запись %r пропущена (имя, argv или timeout негодны, "
                        "либо имя занято командой бота)", path, name)
            continue
        out[name] = ScriptCommand(name, tuple(argv), str(spec.get("help") or name), float(timeout))
    return out


def _tail(text: str) -> str:
    text = text.strip()
    return text if len(text) <= ERR_TAIL else "…" + text[-ERR_TAIL:]


async def _reply_text(msg, text: str) -> None:
    for part in split_for_telegram(text, TEXT_LIMIT):
        await msg.reply_text(part)


async def on_script_command(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    cfg: Config = ctx.application.bot_data["cfg"]
    if not _b._is_allowed(cfg, update):
        return
    msg = update.message
    name = msg.text.split()[0][1:].split("@")[0].lower()
    cmd: ScriptCommand | None = ctx.application.bot_data.get("script_commands", {}).get(name)
    if cmd is None:
        return
    locks: dict[str, asyncio.Lock] = ctx.application.bot_data.setdefault("script_locks", {})
    lock = locks.setdefault(name, asyncio.Lock())
    if lock.locked():
        await msg.reply_text(_("⏳ /{name} уже выполняется, подожди ответ").format(name=name))
        return
    async with lock:
        with tempfile.TemporaryDirectory(prefix="tg-script-") as tmp:
            png = os.path.join(tmp, "out.png")
            argv = [a.replace("{png}", png) for a in cmd.argv] + list(ctx.args or ())
            try:
                rc, out, err = await procs.run_bounded(argv, timeout=cmd.timeout, env=agent_env())
            except TimeoutError:
                await msg.reply_text(_("⚠️ /{name} не уложилась в {sec} с, прервал").format(
                    name=name, sec=int(cmd.timeout)))
                return
            except OSError as e:
                log.warning("script command %s: %s", name, e)
                await msg.reply_text(_("⚠️ /{name} не запустилась: {error}").format(
                    name=name, error=type(e).__name__))
                return
            text = out.decode("utf-8", "replace").strip()
            if rc != 0:
                await _reply_text(msg, _("⚠️ /{name}: код выхода {rc}\n{tail}").format(
                    name=name, rc=rc, tail=_tail(err or text)))
                return
            if os.path.isfile(png) and os.path.getsize(png):
                caption = text if utf16_len(text) <= CAPTION_LIMIT else None
                with open(png, "rb") as f:
                    await msg.reply_photo(f, caption=caption)
                if caption is None and text:
                    await _reply_text(msg, text)
                return
            await _reply_text(msg, text or _("/{name}: пустой ответ").format(name=name))


# В конце: bot импортирует этот модуль при своей загрузке (как tg_limits).
from . import bot as _b  # noqa: E402
