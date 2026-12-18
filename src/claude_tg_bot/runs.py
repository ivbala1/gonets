"""Номер запуска процесса claude.

Номер сессии (sid) живёт через много запусков (`--resume`), поэтому журнал
действий различает запуски по своему номеру: claude_runner заводит его при
старте процесса и снимает в finally. До 03.12.2026 здесь жило и разрешение
карточки плана (убрана в тот день).

Состояние в памяти процесса бота: рестарт бота обрывает и сами запуски.
"""
from __future__ import annotations

import uuid

# sid -> идущие запуски. Два запуска одной сессии разом (обычно его не дают
# замки темы) номера не получают: чей шаг, не различить (ревью Codex 29.10).
_active: dict[str, list[str]] = {}


def start(sid: str) -> str:
    run_id = uuid.uuid4().hex[:12]
    _active.setdefault(sid, []).append(run_id)
    return run_id


def _drop(sid: str, run_id: str) -> None:
    runs = _active.get(sid)
    if runs and run_id in runs:
        runs.remove(run_id)
        if not runs:
            _active.pop(sid, None)


def end(sid: str, run_id: str) -> None:
    _drop(sid, run_id)


def current(sid: str | None) -> str:
    runs = _active.get(sid) if sid else None
    return runs[0] if runs and len(runs) == 1 else ""
