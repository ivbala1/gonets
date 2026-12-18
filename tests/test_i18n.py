"""Язык сообщений: переключение и откат к исходному русскому тексту."""
from __future__ import annotations

import os
import unittest
from pathlib import Path
from unittest.mock import patch

from claude_tg_bot import i18n


class LanguageTests(unittest.TestCase):
    def setUp(self) -> None:
        self._saved = i18n._override

    def tearDown(self) -> None:
        i18n.set_language(self._saved)

    def test_default_is_russian(self) -> None:
        i18n.set_language(None)
        with patch.dict(os.environ, {i18n.LANG_ENV: ""}):
            self.assertEqual(i18n.language(), "ru")
        with patch.dict(os.environ, {i18n.LANG_ENV: "EN"}):
            self.assertEqual(i18n.language(), "en")

    def test_absent_variable_falls_back_to_bot_env_file(self) -> None:
        import tempfile
        i18n.set_language(None)
        with tempfile.TemporaryDirectory() as d:
            env_file = Path(d) / ".env"
            env_file.write_text(f"{i18n.LANG_ENV}=ru\n")
            env = {k: v for k, v in os.environ.items() if k != i18n.LANG_ENV}
            with patch.object(i18n, "ENV_FILE", env_file), patch.dict(os.environ, env, clear=True):
                i18n._env_file_language.cache_clear()
                try:
                    self.assertEqual(i18n.language(), "ru")
                finally:
                    i18n._env_file_language.cache_clear()

    def test_source_language_returns_msgid(self) -> None:
        i18n.set_language("ru")
        self.assertEqual(i18n._("Нет такого текста в каталоге"), "Нет такого текста в каталоге")

    def test_missing_translation_falls_back_to_source(self) -> None:
        i18n.set_language("en")
        self.assertEqual(i18n._("Строка без перевода 12345"), "Строка без перевода 12345")

    def test_unknown_language_falls_back_to_source(self) -> None:
        i18n.set_language("xx")
        self.assertEqual(i18n._("Строка"), "Строка")

    def test_plural(self) -> None:
        forms_ru, forms_en = ("минута", "минуты", "минут"), ("minute", "minutes")
        i18n.set_language("ru")
        self.assertEqual([i18n.plural(n, forms_ru, forms_en) for n in (1, 2, 5, 11, 21, 22, 25)],
                         ["минута", "минуты", "минут", "минут", "минута", "минуты", "минут"])
        # Английского каталога нет (28.11.2026): русский текст и русские формы.
        i18n.set_language("en")
        self.assertEqual([i18n.plural(n, forms_ru, forms_en) for n in (1, 2, 5)],
                         ["минута", "минуты", "минут"])



if __name__ == "__main__":
    unittest.main()
