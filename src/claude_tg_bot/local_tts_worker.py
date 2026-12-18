"""Локальная озвучка ответа: русское Silero v5.5 (голос xenia), английское Kokoro.

Запускается ОТДЕЛЬНЫМ интерпретатором окружения с torch, kokoro-onnx и
num2words (`LOCAL_TTS_PYTHON`), не процессом бота: модели не живут в памяти
бота, падение не роняет его, espeak-ng (GPL-3, его зовёт Kokoro) в процесс бота
не попадает. Решение Ивана 02.12.2026: русский голос Silero `xenia`, английский
другой моделью (разбор в docs/decisions.md).

    python -I local_tts_worker.py <каталог моделей> <голос Kokoro> [--ru]  < текст

Текст в stdin (UTF-8), ответ: OGG/Opus в stdout, код 0. Сбой: код не 0,
причина в stderr. В каталоге моделей `v5_5_ru.pt`, `kokoro-v1.0.onnx`,
`voices-v1.0.bin`.
В смешанной серии даже английский абзац читается голосом xenia (--ru).
"""
from __future__ import annotations

import os
import re
import subprocess
import sys

SAMPLE_RATE = 24000  # Silero умеет 24000, Kokoro отдаёт 24000: без пересчёта
RU_SPEAKER = "xenia"
RU_MAX_CHARS = 800  # Silero берёт не больше ~1000 знаков за вызов
TARGET_RMS = 0.08
THREADS = 4

# Плюс перед ударной гласной. Только однозначные формы, омографы решает Silero.
_STRESS = {
    "звонит": "звон+ит", "позвонит": "позвон+ит", "позвонишь": "позвон+ишь",
    "договор": "догов+ор", "договоры": "догов+оры", "договоров": "догов+оров",
    "каталог": "катал+ог", "каталоге": "катал+оге", "квартал": "кварт+ал",
    "средства": "ср+едства", "включит": "включ+ит", "началась": "начал+ась",
}
_NAMES = {
    "github": "гитх+аб", "telegram": "телегр+ам", "python": "п+айтон",
    "api": "эй пи ай", "chatgpt": "чат джи пи ти", "openai": "оупен эй ай",
    "claude": "клод", "codex": "к+одекс", "docker": "д+окер", "google": "г+угл",
    "todoist": "туду+ист", "gmail": "джим+ейл", "linkedin": "линкед+ин",
}
_LATIN = re.compile("[A-Za-z]+(?:['’][A-Za-z]+)*")


def _phonemes(words: list[str]) -> list[str]:
    # Уже установлен с Kokoro. Инициализация путей без загрузки модели голоса.
    from kokoro_onnx.tokenizer import Tokenizer
    from phonemizer.backend import EspeakBackend

    Tokenizer()
    return EspeakBackend("en-us", with_stress=True).phonemize(words, strip=True)


_SOUNDS = str.maketrans({
    **dict(zip("abcdefghijklmnopqrstuvwxyz", "абкдефгхийклмнопкрстуввксз")),
    "æ": "э", "ɑ": "а", "ɐ": "а", "ʌ": "а", "ə": "э", "ɛ": "э", "ɪ": "и",
    "ᵻ": "и", "ɚ": "эр", "ɜ": "ёр", "ɔ": "о", "ɒ": "о", "ʊ": "у", "ɹ": "р",
    "ʃ": "ш", "ʒ": "ж", "θ": "с", "ð": "з", "ŋ": "нг", "ɡ": "г", "ɾ": "т",
    "w": "в", "j": "й", "y": "и", "ˈ": "+", "ˌ": "", "ː": "",
})


def _russian_sounds(phones: str) -> str:
    for src, dst in (("ŋɡ", "нг"), ("tʃ", "ч"), ("dʒ", "дж"), ("aɪ", "ай"), ("eɪ", "эй"),
                     ("ɔɪ", "ой"), ("oʊ", "оу"), ("aʊ", "ау"), ("ju", "ю")):
        phones = phones.replace(src, dst)
    return phones.translate(_SOUNDS).replace("+ё", "ё")


def prepare(text: str, force_ru: bool = False) -> tuple[str, str]:
    if not force_ru and not re.search("[А-Яа-яЁё]", text) and _LATIN.search(text):
        return "en", text
    text = re.sub("[А-Яа-яЁё]+", lambda m: _STRESS.get(m[0].lower(), m[0]), text)
    names = {}
    words = list(dict.fromkeys(w for w in _LATIN.findall(text) if w.lower() not in _NAMES))
    if words:
        for word, phones in zip(words, _phonemes(words), strict=True):
            names[word] = _russian_sounds(phones or word.lower())
    return "ru", _LATIN.sub(lambda m: _NAMES.get(m[0].lower()) or names[m[0]], text)


_MONTHS = ("января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа",
           "сентября", "октября", "ноября", "декабря")
# Дата: месяц двумя цифрами («06.01.2027», «15.12»), чтобы «3.5» осталось числом.
_DATE = re.compile(r"(?:(?<![А-Яа-яЁё])(?P<prep>[Дд]о|[Сс]о?|[Оо]т|[Пп]осле|[Кк]о?|[Пп]о)\s+)?"
                   r"(?<![\d.,])(?P<day>\d{1,2})\.(?P<month>\d{2})(?:\.(?P<year>\d{4}|\d{2}))?(?!\d|[.,]\d)")
# Падеж дня по предлогу: «до шестого января», «к шестому», иначе «шестое».
_GENITIVE_PREPS = {"до", "с", "со", "от", "после"}
_DATIVE_PREPS = {"к", "ко"}  # «по 23.12» включительно: «по двадцать третье»
_GROUPS = re.compile(r"(?<![\d.,])\d{1,3}(?:[ \u00a0\u202f]\d{3})+(?![\d])")
_UNITS = {"%": ("процент", "процента", "процентов"), "₽": ("рубль", "рубля", "рублей"),
          "$": ("доллар", "доллара", "долларов"), "€": ("евро",) * 3, "₾": ("лари",) * 3}
_UNIT = re.compile(r"(\d+(?:[.,]\d+)?)\s?([%₽$€₾])|\$\s?(\d+(?:[.,]\d+)?)")
_NUMBER = re.compile(r"\d+(?:[.,]\d+)?")


def _plural(number: str, forms: tuple[str, str, str]) -> str:
    if not number.isdigit():
        return forms[1]  # дробь: «три целых пять десятых процента»
    n = int(number)
    if n % 10 == 1 and n % 100 != 11:
        return forms[0]
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return forms[1]
    return forms[2]


def _ordinal(n: int, case: str) -> str:
    """Порядковое: средний род («шестое»), родительный («седьмого») или
    дательный («третьему»)."""
    from num2words import num2words

    word = num2words(n, lang="ru", to="ordinal")
    soft = word.endswith("ий")  # «третий»: «третье», «третьего», «третьему»
    endings = {"neuter": ("ье", "ое"), "genitive": ("ьего", "ого"), "dative": ("ьему", "ому")}[case]
    return word[:-2] + endings[0 if soft else 1]


def numbers_to_words(text: str) -> str:
    """Silero цифры молча пропускает: даты, суммы, проценты и числа словами."""
    from num2words import num2words

    def number(raw: str) -> str:
        raw = raw.replace(",", ".")
        try:
            return num2words(float(raw) if "." in raw else int(raw), lang="ru")
        except (ValueError, OverflowError, NotImplementedError):
            return raw

    def date(m: re.Match) -> str:
        day, month, year, prep = int(m["day"]), int(m["month"]), m["year"], m["prep"]
        if not (1 <= day <= 31 and 1 <= month <= 12):
            return m.group(0)
        case = ("genitive" if (prep or "").lower() in _GENITIVE_PREPS else
                "dative" if (prep or "").lower() in _DATIVE_PREPS else "neuter")
        words = f"{_ordinal(day, case)} {_MONTHS[month - 1]}"
        if year:
            words += f" {_ordinal(int(year), 'genitive')} года"
        return f"{prep} {words}" if prep else words

    def unit(m: re.Match) -> str:
        value, sign = (m.group(1), m.group(2)) if m.group(1) else (m.group(3), "$")
        return f"{number(value)} {_plural(value, _UNITS[sign])}"

    text = _DATE.sub(date, text)
    text = _GROUPS.sub(lambda m: re.sub(r"\D", "", m.group(0)), text)
    text = _UNIT.sub(unit, text)
    return _NUMBER.sub(lambda m: number(m.group(0)), text)


def _ru_parts(text: str) -> list[str]:
    """Куски до RU_MAX_CHARS по предложениям, длинное предложение по словам."""
    parts: list[str] = []
    cur = ""
    for sent in re.split(r"(?<=[.!?…\n])\s+", text):
        while len(sent) > RU_MAX_CHARS:
            cut = sent.rfind(" ", 0, RU_MAX_CHARS)
            cut = cut if cut > 0 else RU_MAX_CHARS
            parts.append(sent[:cut])
            sent = sent[cut:].lstrip()
        if cur and len(cur) + 1 + len(sent) > RU_MAX_CHARS:
            parts.append(cur)
            cur = sent
        else:
            cur = f"{cur} {sent}" if cur else sent
    if cur:
        parts.append(cur)
    return [p for p in parts if re.search(r"\w", p)]


class _Voices:
    def __init__(self, model_dir: str, en_voice: str) -> None:
        self.model_dir = model_dir
        self.en_voice = en_voice
        self._ru = self._en = None

    def ru(self, text: str):
        import numpy as np
        import torch

        if self._ru is None:
            torch.set_num_threads(THREADS)
            imp = torch.package.PackageImporter(os.path.join(self.model_dir, "v5_5_ru.pt"))
            self._ru = imp.load_pickle("tts_models", "model")
            self._ru.to(torch.device("cpu"))
        audio = [self._ru.apply_tts(text=part, speaker=RU_SPEAKER, sample_rate=SAMPLE_RATE,
                                    put_accent=True, put_yo=True).numpy()
                 for part in _ru_parts(numbers_to_words(text))]
        return np.concatenate(audio) if audio else np.zeros(0, dtype=np.float32)

    def en(self, text: str):
        if self._en is None:
            os.environ.setdefault("OMP_NUM_THREADS", str(THREADS))
            from kokoro_onnx import Kokoro

            self._en = Kokoro(os.path.join(self.model_dir, "kokoro-v1.0.onnx"),
                              os.path.join(self.model_dir, "voices-v1.0.bin"))
        # Голоса b* британские (bf_emma), остальные американские (af_heart).
        lang = "en-gb" if self.en_voice.startswith("b") else "en-us"
        samples, rate = self._en.create(text.strip(), voice=self.en_voice, speed=1.0, lang=lang)
        if rate != SAMPLE_RATE:
            raise RuntimeError(f"kokoro sample rate {rate}")
        return samples


def _level(audio):
    import numpy as np

    audio = np.asarray(audio, dtype=np.float32)
    rms = float(np.sqrt(np.mean(audio ** 2))) if audio.size else 0.0
    if rms > 1e-4:
        audio = audio * (TARGET_RMS / rms)
    return np.clip(audio, -0.99, 0.99)


def synthesize(text: str, model_dir: str, en_voice: str, force_ru: bool = False) -> bytes:
    voices = _Voices(model_dir, en_voice)
    lang, piece = prepare(text, force_ru)
    audio = voices.ru(piece) if lang == "ru" else voices.en(piece)
    if not len(audio):
        raise RuntimeError("nothing to speak")
    pcm = _level(audio).astype("<f4").tobytes()
    return subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-f", "f32le", "-ar", str(SAMPLE_RATE), "-ac", "1",
         "-i", "-", "-c:a", "libopus", "-b:a", "32k", "-application", "voip", "-f", "ogg", "-"],
        input=pcm, check=True, capture_output=True, timeout=120,
    ).stdout


def main(argv: list[str]) -> int:
    if len(argv) != 3 and not (len(argv) == 4 and argv[3] == "--ru"):
        print("usage: local_tts_worker.py <model_dir> <kokoro_voice> [--ru]  < text", file=sys.stderr)
        return 2
    text = sys.stdin.buffer.read().decode("utf-8")
    sys.stdout.buffer.write(synthesize(text, argv[1], argv[2], force_ru=len(argv) == 4))
    sys.stdout.buffer.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
