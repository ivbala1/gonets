"""Команды-программы из SCRIPT_COMMANDS_FILE (просьба Ивана 10.12.2026, /termo)."""
import asyncio
import json
import sys
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock

from claude_tg_bot import tg_scripts

PY = sys.executable
# Пишет картинку по пути из argv[1], печатает свои аргументы после него.
WRITER = "import sys; open(sys.argv[1],'wb').write(b'PNG'); print('сводка', *sys.argv[2:])"


def _ctx(tmp_path, commands, args=()):
    app = MagicMock()
    app.bot_data = {"cfg": NS(allowed_user_ids={7}, allowed_chat_ids=set()), "script_commands": commands}
    ctx = MagicMock()
    ctx.application = app
    ctx.args = list(args)
    return ctx


def _update(text):
    msg = MagicMock()
    msg.text = text
    msg.reply_text = AsyncMock()
    msg.reply_photo = AsyncMock()
    chat = NS(id=7, type="private")
    return NS(message=msg, effective_user=NS(id=7), effective_chat=chat, effective_message=msg), msg


def _cmd(argv, timeout=20):
    return {"termo": tg_scripts.ScriptCommand("termo", tuple(argv), "комната", timeout)}


def test_load_skips_bad_and_taken(tmp_path):
    path = tmp_path / "c.json"
    path.write_text(json.dumps({
        "termo": {"argv": ["python3", "x.py"], "help": "комната"},
        "Bad-Name": {"argv": ["a"]},
        "status": {"argv": ["a"]},
        "noargv": {"argv": []},
        "slow": {"argv": ["a"], "timeout": 9999},
        "flag": {"argv": ["a"], "timeout": True},
    }), encoding="utf-8")
    got = tg_scripts.load_commands(str(path), {"status"})
    assert list(got) == ["termo"]
    assert got["termo"].argv == ("python3", "x.py") and got["termo"].timeout == 60


def test_load_empty_setting_and_missing_file(tmp_path):
    assert tg_scripts.load_commands("", set()) == {}
    assert tg_scripts.load_commands(str(tmp_path / "нет.json"), set()) == {}
    (tmp_path / "bad.json").write_text("{", encoding="utf-8")
    assert tg_scripts.load_commands(str(tmp_path / "bad.json"), set()) == {}
    assert (tmp_path / "bad.json").exists()  # чужой файл не откладывается


def test_photo_with_caption_and_user_args(tmp_path):
    upd, msg = _update("/termo@bot 7")
    asyncio.run(tg_scripts.on_script_command(upd, _ctx(tmp_path, _cmd([PY, "-c", WRITER, "{png}"]), ["7"])))
    msg.reply_photo.assert_awaited_once()
    assert msg.reply_photo.await_args.kwargs["caption"] == "сводка 7"
    msg.reply_text.assert_not_awaited()


def test_text_only_when_no_picture(tmp_path):
    upd, msg = _update("/termo")
    asyncio.run(tg_scripts.on_script_command(upd, _ctx(tmp_path, _cmd([PY, "-c", "print('только текст')"]))))
    msg.reply_photo.assert_not_awaited()
    assert msg.reply_text.await_args.args[0] == "только текст"


def test_long_text_goes_after_picture(tmp_path):
    script = "import sys; open(sys.argv[1],'wb').write(b'PNG'); print('я' * 1500)"
    upd, msg = _update("/termo")
    asyncio.run(tg_scripts.on_script_command(upd, _ctx(tmp_path, _cmd([PY, "-c", script, "{png}"]))))
    assert msg.reply_photo.await_args.kwargs["caption"] is None
    assert msg.reply_text.await_args.args[0] == "я" * 1500


def test_error_code_shows_tail(tmp_path):
    upd, msg = _update("/termo")
    script = "import sys; sys.exit('Chrome не найден')"
    asyncio.run(tg_scripts.on_script_command(upd, _ctx(tmp_path, _cmd([PY, "-c", script]))))
    text = msg.reply_text.await_args.args[0]
    assert "код выхода 1" in text and "Chrome не найден" in text


def test_timeout_and_missing_program(tmp_path):
    upd, msg = _update("/termo")
    asyncio.run(tg_scripts.on_script_command(
        upd, _ctx(tmp_path, _cmd([PY, "-c", "import time; time.sleep(5)"], timeout=0.5))))
    assert "не уложилась" in msg.reply_text.await_args.args[0]
    upd, msg = _update("/termo")
    asyncio.run(tg_scripts.on_script_command(upd, _ctx(tmp_path, _cmd([str(tmp_path / "нет")]))))
    assert "не запустилась" in msg.reply_text.await_args.args[0]


def test_stranger_gets_nothing(tmp_path):
    upd, msg = _update("/termo")
    upd.effective_user = NS(id=8)
    asyncio.run(tg_scripts.on_script_command(upd, _ctx(tmp_path, _cmd([PY, "-c", "print(1)"]))))
    msg.reply_text.assert_not_awaited()
    msg.reply_photo.assert_not_awaited()
