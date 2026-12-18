"""Append-only журнал tool-approvals. Пишется строго JSONL, одна строка = одно событие.

Формат строки: {"ts": "...", "aid": "...", "tool": "...", "decision": "...", "snippet": "..."}
и, когда известны, "sid" (сессия) и "run" (запуск процесса claude, runs.py).
До 03.12.2026 бывало и "plan" (aid карточки плана, убранной в тот день).

Дописывание через jsonstore.jsonl_append: одна запись под flock файла, так что
одновременные вызовы из тасков бота и процессов хука строк не перемешают.

Файлы месячные (с 09.11.2026, этап 1 уборки): вызывающие передают базовый путь
`state/audit.jsonl`, запись идёт в `state/audit-ГГГГ-ММ.jsonl` по месяцу
события; файл выбирает этот модуль, внешней ротации нет. Хранится KEEP_MONTHS
месяцев (`prune`, зовёт суточная уборка бота). Прежний общий файл один раз
разносится по месяцам (`split_legacy`). Читать через `files` и `tail`, не
открывать базовый путь напрямую.
"""
from __future__ import annotations

import json
import logging
import re
import shlex
from datetime import datetime
from pathlib import Path
from typing import Any

from . import config, jsonstore, outbound

log = logging.getLogger(__name__)

SNIPPET_LIMIT = 500
# Журнал нужен разбору карточек и случаев (tools/replay_reads.py, разборы
# docs/audit-*): год истории, не меньше шести месяцев по решению 09.11.2026.
KEEP_MONTHS = 12
_MONTH_RE = re.compile(r"^(\d{4})-(\d{2})$")


def month_file(path: Path, when: datetime | None = None) -> Path:
    """Файл месяца для базового пути: state/audit.jsonl -> state/audit-2026-11.jsonl."""
    when = when or config.now_local()
    return path.with_name(f"{path.stem}-{when:%Y-%m}{path.suffix}")


def _month_of(path: Path, f: Path) -> tuple[int, int] | None:
    prefix, suffix = f"{path.stem}-", path.suffix
    if not (f.name.startswith(prefix) and f.name.endswith(suffix)):
        return None
    m = _MONTH_RE.match(f.name[len(prefix):len(f.name) - len(suffix)])
    return (int(m.group(1)), int(m.group(2))) if m else None


def month_files(path: Path) -> list[Path]:
    """Месячные файлы базового пути, от старых к новым (ссылки не берутся)."""
    try:
        found = [(m, f) for f in path.parent.iterdir()
                 if (m := _month_of(path, f)) and f.is_file() and not f.is_symlink()]
    except OSError:
        return []
    return [f for _m, f in sorted(found)]


def files(path: Path) -> list[Path]:
    """Всё, что читать: прежний общий файл (пока не разнесён), затем месяцы.
    Путь к одному месячному файлу даёт его самого."""
    legacy = [path] if path.is_file() else []
    return legacy + month_files(path)


def tail(path: Path, max_bytes: int) -> list[dict]:
    """Хвост журнала: по max_bytes с двух последних месяцев (событие рана на
    стыке месяцев не теряется) и прежнего файла, если он ещё есть."""
    out: list[dict] = []
    for f in ([path] if path.is_file() else []) + month_files(path)[-2:]:
        out.extend(jsonstore.jsonl_tail(f, max_bytes))
    return out


def _ts_month(line: bytes) -> str | None:
    try:
        ts = json.loads(line.decode("utf-8"))["ts"]
        datetime.fromisoformat(ts)
        return ts[:7] if _MONTH_RE.match(ts[:7]) else None
    except (ValueError, KeyError, TypeError):
        return None


def split_legacy(path: Path) -> int:
    """Разнести прежний общий файл по месячным (один раз, при первой уборке
    после выкатки). Строка без читаемого времени идёт в месяц соседней
    строки выше. Каждый месяц вставляется перед уже записанным в его файл
    (новые события там позже), затем прежний файл переписывается без него:
    обрыв посреди переноса месяц не удваивает (вставленный в начало файла
    месяца не вставляется снова). Писатель этого
    файла один, процесс бота (approval через мост), новый код в него не пишет.
    Возвращает число перенесённых строк."""
    if path.is_symlink() or not path.is_file():
        return 0
    # Две уборки разом (второй экземпляр бота) не вставят месяц дважды.
    with jsonstore.file_lock(path.with_name(path.name + ".split.lock")):
        if path.is_symlink() or not path.is_file():
            return 0
        return _split_locked(path)


def _split_locked(path: Path) -> int:
    lines = [ln for ln in path.read_bytes().split(b"\n") if ln.strip()]
    order: list[str] = []
    by_month: dict[str, list[bytes]] = {}
    current = None
    for ln in lines:
        current = _ts_month(ln) or current
        key = current or ""
        if key not in by_month:
            by_month[key] = []
            order.append(key)
        by_month[key].append(ln)
    if "" in by_month:
        # Битые строки до первой читаемой: в первый настоящий месяц.
        first = next((k for k in order if k), None)
        if first is None:
            first = datetime.fromtimestamp(path.stat().st_mtime, config.local_zone()).strftime("%Y-%m")
            by_month[first] = []
            order.append(first)
        by_month[first][:0] = by_month.pop("")
        order.remove("")
    moved = 0
    for i, key in enumerate(order):
        target = path.with_name(f"{path.stem}-{key}{path.suffix}")
        chunk = b"\n".join(by_month[key]) + b"\n"
        # Обрыв после вставки, но до перезаписи прежнего файла: месяц уже
        # стоит в начале своего файла, второй раз его не вставлять.
        try:
            with open(target, "rb") as f:
                done = f.read(len(chunk)) == chunk
        except FileNotFoundError:
            done = False
        if not done:
            jsonstore.jsonl_prepend(target, chunk)
        moved += len(by_month[key])
        rest = [ln for k in order[i + 1:] for ln in by_month[k]]
        if rest:
            jsonstore.write_text(path, b"\n".join(rest) + b"\n")
        else:
            path.unlink()
    return moved


def prune(path: Path, keep_months: int = KEEP_MONTHS, now: datetime | None = None) -> list[Path]:
    """Удалить месячные файлы старше keep_months месяцев (текущий считается)."""
    now = now or config.now_local()
    border = now.year * 12 + now.month - 1 - (keep_months - 1)
    gone = []
    for f in month_files(path):
        y, m = _month_of(path, f)
        if y * 12 + m - 1 < border:
            f.unlink(missing_ok=True)
            gone.append(f)
    return gone


# Вид действия вместо текста (решение Ивана 29.11.2026, вариант А: «чтобы ключи по
# определению туда не могли попасть»). Остаются программа, подкоманда сразу за ней,
# флаги без значений, имена переменных, имена сайтов и разделители; значения
# аргументов, текст в кавычках и тело heredoc заменяются на «…». Точная команда за
# последний месяц есть в расшифровке сессии (`tools/replay_reads.py --transcripts`).
SHAPE_VERSION = 2
_GAP = "…"
_REDIRECTS = {">", ">>", "<", "<<", "<<-", "<<<", ">&", "&>", "<&"}
_OPS = {";", "&&", "||", "|", "|&", "&", "(", ")", "{", "}", "!"} | _REDIRECTS
_PROGRAM = re.compile(r"[a-z][a-z0-9._+-]{0,29}")  # имя программы без каталога, цифр не больше трёх
_SUBCOMMAND = re.compile(r"[a-z][a-z-]{0,19}")      # git push, systemctl restart
_NO_SUBCOMMAND = {"echo", "printf"}                 # слово за ними это текст (`echo pass | sudo -S`)
_SHORT_FLAG = re.compile(r"-[A-Za-z]{1,3}")
_LONG_FLAG = re.compile(r"(--[a-z][a-z0-9-]{0,30})(=.*)?", re.S)
_ASSIGN = re.compile(r"([A-Za-z_][A-Za-z0-9_]{0,40})=.*", re.S)
# Хост за последней `@` перед путём: пароль с `@` без кодирования не принимается за хост.
_URL_HOST = re.compile(r"(?i)\b[a-z][a-z0-9+.-]{0,15}://(?:[^\s/?#]*@)?([a-z0-9.-]+)")
# Только строчные: значение с точкой (`Xy7Kp9.Qwerty`) за имя сайта не идёт.
_HOST = re.compile(r"(?:[^\s@/:]*@)?((?:[a-z0-9-]{1,63}\.)+[a-z]{2,24}|\d{1,3}(?:\.\d{1,3}){3})")
_DOTTED = re.compile(r"[a-z_]{1,30}(?:\.[a-z_]{1,30}){1,5}")  # модуль python, имя файла
_PATH_PART = re.compile(r"[\w.@+-]{1,40}")
_QUOTING = re.compile(r"['\"`$\\]")  # слово с кавычками или подстановкой: текст, не имя


def _bare(text: str) -> str:
    """Команда без тел heredoc и комментариев, строки через « ; ». Разбор
    оболочки общий с защитой (`outbound._shell_scan`, как bash 5): метка с
    дефисом, `<<\\EOF`, отступ перед ограничителем и `#` перед строкой с флагом
    понимаются так же, как их исполнит bash."""
    _single, comments, docs, _subs = outbound._shell_scan(text)
    cuts = sorted([*comments, *((d.body_start, d.end) for d in docs if d.end > d.body_start)])
    parts: list[str] = []
    at = 0
    for a, b in cuts:
        if b <= at:
            continue
        parts.append(text[at:max(a, at)])
        parts.append("\n")
        at = b
    parts.append(text[at:])
    lines = "".join(parts).replace("\\\n", " ").split("\n")
    return " ; ".join(ln for ln in lines if ln.strip())


def _tokens(text: str) -> list[str]:
    # Без снятия кавычек: слово в кавычках остаётся с ними и даёт «…».
    lexer = shlex.shlex(text, posix=False, punctuation_chars=True)
    lexer.whitespace_split = True
    try:
        return list(lexer)
    except ValueError:  # кавычка без пары: слова как есть, кавычки в них дают «…»
        return text.split()


def command_shape(command: str) -> str:
    out: list[str] = []
    at_program = False
    program = ""
    for tok in _tokens(_bare(command)):
        first, after = at_program or not out, program
        at_program, program = False, ""
        if tok in _OPS:
            out.append(tok)
            at_program = tok not in _REDIRECTS
            continue
        hosts = [h.lower() for h in _URL_HOST.findall(tok)]
        plain = not _QUOTING.search(tok)
        if hosts:
            out.append(" ".join(f"[{h}]" for h in hosts))
        elif first and (m := _ASSIGN.fullmatch(tok)):
            out.append(f"{m.group(1)}={_GAP}")
            at_program = True
        elif (first and plain and _PROGRAM.fullmatch(name := tok.rsplit("/", 1)[-1])
              and sum(ch.isdigit() for ch in name) <= 3):
            out.append(name)
            program = name
        elif after and after not in _NO_SUBCOMMAND and plain and _SUBCOMMAND.fullmatch(tok):
            out.append(tok)
        elif _SHORT_FLAG.fullmatch(tok):
            out.append(tok)
        elif m := _LONG_FLAG.fullmatch(tok):
            out.append(m.group(1) + (f"={_GAP}" if m.group(2) else ""))
        elif plain and _DOTTED.fullmatch(tok):
            out.append(tok)
        elif plain and (m := _HOST.fullmatch(tok)):
            out.append(f"[{m.group(1)}]")
        elif not out or out[-1] != _GAP:
            out.append(_GAP)
    shape = re.sub(f"{_GAP}(?: ; {_GAP})+", _GAP, " ".join(out))
    if "--dry-run" in command and "--dry-run" not in shape:
        shape += " --dry-run"  # сухой прогон внутри `ssh host '…'`: футер его отсекает
    return shape


def _path_shape(path: str) -> str:
    return "/".join(part if not part or part == "~" or _PATH_PART.fullmatch(part) else _GAP
                    for part in path.split("/"))


def _snippet(tool_input: dict[str, Any]) -> str:
    """Вид действия для журнала: значений аргументов и текста нет (см. выше)."""
    if "chat_id" in tool_input:
        # Отправка MCP: адресат нужен замеру карточек (себе или нет), текст нет.
        s = json.dumps({"chat_id": str(tool_input.get("chat_id", ""))[:64],
                        "fields": sorted(k for k in tool_input if k != "chat_id")}, ensure_ascii=False)
    elif "command" in tool_input:
        s = command_shape(str(tool_input.get("command", "")))
    elif "file_path" in tool_input:
        s = _path_shape(str(tool_input.get("file_path", "")))
    elif "url" in tool_input:
        s = " ".join(f"[{h.lower()}]" for h in _URL_HOST.findall(str(tool_input.get("url", "")))) or _GAP
    else:
        s = "{" + ", ".join(sorted(map(str, tool_input))) + "}"
    return s[:SNIPPET_LIMIT]


def _safe_snippet(tool_input: dict[str, Any]) -> str:
    """Разбор вида не должен ронять хук одобрения: на непонятном вводе «…»."""
    try:
        return _snippet(tool_input)
    except Exception:
        log.exception("audit: вид действия не разобран")
        return _GAP


def _why_shape(reason: str) -> str:
    """Причина карточки «необратимое на сервере заказчика: <кусок команды>»:
    кусок в виде команды, как snippet (в нём бывает токен или пароль)."""
    head, sep, word = str(reason).partition(": ")
    if not sep:
        return head
    try:
        return head + sep + command_shape(word)
    except Exception:  # хук одобрения не падает из-за журнала
        log.exception("audit: вид причины не разобран")
        return head + sep + _GAP


def write_event(
    path: Path,
    *,
    approval_id: str,
    tool_name: str,
    tool_input: dict[str, Any],
    decision: str,
    session_id: str = "",
    run_id: str = "",
    why: list[str] | None = None,
) -> None:
    event = {
        "ts": datetime.now().astimezone().isoformat(timespec="seconds"),
        "aid": approval_id,
        "tool": tool_name,
        "decision": decision,
        "snippet": _safe_snippet(tool_input),
        "v": SHAPE_VERSION,
    }
    for key, value in (("sid", session_id), ("run", run_id)):
        if value:
            event[key] = value
    if why:
        # Почему карточка: причины serious.py (замер tools/replay_reads.py).
        event["why"] = [_why_shape(w) for w in why]
    try:
        # 0o600 (и старому файлу): в записях до 29.11.2026 snippet это текст
        # команды, журнал не должен быть world-readable.
        jsonstore.jsonl_append(month_file(path), event)
    except Exception:
        log.exception("audit log write failed (aid=%s)", approval_id)
