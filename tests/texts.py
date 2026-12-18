"""Сверка текстов бота: ожидаемый текст берётся той же функцией `_()`, что и
в коде, msgid пишется целиком, как в исходнике."""
from __future__ import annotations

import re
import string

from claude_tg_bot.i18n import _


def stop_word() -> str:
    """Слово остановки в тексте бота («стоп» / «stop»), из каталога."""
    return _(". Остановить: «стоп»").rsplit(" ", 1)[-1]


def msg_re(msgid: str) -> str:
    """Регулярка для assertRegex: перевод msgid, подстановки {name} любым текстом."""
    out = []
    for literal, field, _spec, _conv in string.Formatter().parse(_(msgid)):
        out.append(re.escape(literal))
        if field is not None:
            out.append(".*?")
    return "(?s)" + "".join(out)
