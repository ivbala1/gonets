"""Локальная озвучка (решение Ивана 02.12.2026, docs/decisions.md): русское
Silero xenia, английское Kokoro, отдельным процессом; OpenAI запасной."""
from __future__ import annotations

import asyncio
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from claude_tg_bot import local_tts_worker as worker
from claude_tg_bot import voice


def _cfg(py: str = "", model_dir: str = "") -> SimpleNamespace:
    return SimpleNamespace(local_tts_python=py, local_tts_model_dir=model_dir, local_tts_en_voice="af_heart",
                           voice_reply_max_chars=4000)


def _models(d: str) -> None:
    for name in voice.LOCAL_TTS_MODEL_FILES:
        (Path(d) / name).write_bytes(b"x")


class SplitTests(unittest.TestCase):
    def test_one_voice(self) -> None:
        self.assertEqual(worker.prepare("Проверь Telegram и GitHub."),
                         ("ru", "Проверь телегр+ам и гитх+аб."))
        self.assertEqual(worker.prepare("Python 3. Потом"), ("ru", "п+айтон 3. Потом"))
        self.assertEqual(worker.prepare("I haven't seen it."), ("en", "I haven't seen it."))
        self.assertEqual(worker.prepare("GitHub", force_ru=True), ("ru", "гитх+аб"))
        self.assertEqual(worker.prepare("42"), ("ru", "42"))

    def test_stress_and_unknown_words(self) -> None:
        with patch.object(worker, "_phonemes", return_value=["həlˈoʊ", "wˈɜːld"]):
            self.assertEqual(worker.prepare("Звонит: Hello world!"),
                             ("ru", "звон+ит: хэл+оу вёрлд!"))
        self.assertEqual(worker.prepare("Договоры и договор."), ("ru", "догов+оры и догов+ор."))

    def test_ru_parts_bounded(self) -> None:
        text = ("Слово " * 400).strip() + ". Второе предложение."
        parts = worker._ru_parts(text)
        self.assertTrue(all(len(p) <= worker.RU_MAX_CHARS for p in parts))
        self.assertEqual(" ".join(parts).split(), text.split())


try:
    import num2words  # noqa: F401  есть только в окружении рабочего процесса
except ImportError:
    num2words = None


@unittest.skipIf(num2words is None, "num2words только в окружении озвучки")
class NumbersTests(unittest.TestCase):
    def test_dates_sums_percents(self) -> None:
        # Ревью 03.12.2026: «06.01.2027» читалось дробью, «12 500» двумя числами.
        self.assertEqual(worker.numbers_to_words("До 06.01.2027, 12 500 лари, скидка 15%."),
                         "До шестого января две тысячи двадцать седьмого года, двенадцать тысяч пятьсот "
                         "лари, скидка пятнадцать процентов.")
        self.assertEqual(worker.numbers_to_words("Срок 15.12, к 03.12"),
                         "Срок пятнадцатое декабря, к третьему декабря")
        self.assertEqual(worker.numbers_to_words("3,5 часа, 21 рубль"),
                         "три целых пять десятых часа, двадцать один рубль")


class ReadyTests(unittest.TestCase):
    def test_needs_python_and_all_model_files(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            self.assertFalse(voice.local_tts_ready(_cfg()))
            self.assertFalse(voice.local_tts_ready(_cfg(sys.executable, d)))
            _models(d)
            self.assertFalse(voice.local_tts_ready(_cfg(d + "/python", d)))
            self.assertTrue(voice.local_tts_ready(_cfg(sys.executable, d)))
            self.assertFalse(voice.local_tts_ready(SimpleNamespace()))


class SynthesizeTests(unittest.TestCase):
    """Настоящий подпроцесс: вместо обработчика моделей маленький скрипт."""

    def _run(self, body: str, client=None, text: str = "Привет") -> bytes:
        with tempfile.TemporaryDirectory() as d:
            _models(d)
            w = Path(d) / "w.py"
            w.write_text("import sys\n" + body)
            with patch.object(voice, "LOCAL_TTS_WORKER", w):
                return asyncio.run(voice.synthesize(client, _cfg(sys.executable, d), text))

    def test_local_gets_text_on_stdin_and_args(self) -> None:
        out = self._run("t = sys.stdin.buffer.read()\n"
                        "sys.stdout.buffer.write(b'OggS' + t + b'|' + sys.argv[2].encode())\n")
        self.assertEqual(out, "OggSПривет|af_heart".encode())

    def test_local_failure_falls_back_to_openai(self) -> None:
        with patch.object(voice, "synthesize_openai", AsyncMock(return_value=b"openai")) as oa:
            out = self._run("sys.stderr.write('boom\\n'); sys.exit(3)\n", client=object())
        self.assertEqual(out, b"openai")
        oa.assert_awaited_once()

    def test_bad_output_falls_back(self) -> None:
        with patch.object(voice, "synthesize_openai", AsyncMock(return_value=b"openai")):
            self.assertEqual(self._run("print('not ogg')\n", client=object()), b"openai")

    def test_local_failure_without_openai_raises(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "exit 3: boom"):
            self._run("sys.stderr.write('boom\\n'); sys.exit(3)\n")

    def test_timeout_falls_back(self) -> None:
        with patch.object(voice, "LOCAL_TTS_TIMEOUT_SEC", 0.5), \
                patch.object(voice, "synthesize_openai", AsyncMock(return_value=b"openai")):
            self.assertEqual(self._run("import time; time.sleep(5)\n", client=object()), b"openai")

    def test_timeout_grows_with_latin_and_speakable(self) -> None:
        self.assertEqual(voice.local_tts_timeout("Привет, мир"), voice.LOCAL_TTS_TIMEOUT_SEC)
        self.assertGreater(voice.local_tts_timeout("word " * 200), voice.LOCAL_TTS_TIMEOUT_SEC + 10)
        self.assertFalse(voice.speakable(" 👍 — "))
        self.assertTrue(voice.speakable("Ок 👍"))
        self.assertTrue(voice.speakable("42"))

    def test_no_local_uses_openai_and_none_raises(self) -> None:
        cfg = _cfg()
        with patch.object(voice, "synthesize_openai", AsyncMock(return_value=b"openai")):
            self.assertEqual(asyncio.run(voice.synthesize(object(), cfg, "x")), b"openai")
        with self.assertRaisesRegex(RuntimeError, "no TTS"):
            asyncio.run(voice.synthesize(None, cfg, "x"))
        self.assertFalse(voice.tts_available(None, cfg))
        self.assertTrue(voice.tts_available(object(), cfg))


if __name__ == "__main__":
    unittest.main()
