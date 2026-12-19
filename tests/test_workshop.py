"""Мастерская помощника (проект Домового 22.10.2026, решение Ивана 3а): тема для
долгой работы; модель и усилие по умолчанию, итог и сбой в личку, вопрос
текстом, карточки в личке, /cancel и /status из лички, перезапуск в два шага."""
from __future__ import annotations

import asyncio
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from claude_tg_bot import approval  # noqa: E402
from claude_tg_bot import bot as botmod  # noqa: E402
from claude_tg_bot.i18n import _  # noqa: E402
from test_review_bot_main import GROUP, _Base, _msg  # noqa: E402

WS = f"{GROUP}:77"


class WorkshopDefaultsTests(unittest.TestCase):
    def _ctx(self, **bot_data):
        cfg = SimpleNamespace(workshop_chat_key=WS, workshop_model="opus", workshop_effort="high",
                              workshop_scope="Мастерская: прочитай workshop.md", model="", effort_level="medium")
        return SimpleNamespace(application=SimpleNamespace(bot_data={"cfg": cfg, **bot_data})), cfg

    def test_model_effort_scope_defaults_and_overrides(self) -> None:
        ctx, cfg = self._ctx()
        self.assertEqual(botmod._model_for(ctx, cfg, WS), "opus")
        self.assertEqual(botmod._effort_for(ctx, cfg, WS), "high")
        self.assertIn("workshop.md", botmod._scope_note(ctx, WS))
        self.assertEqual(botmod._effort_for(ctx, cfg, str(GROUP)), "medium")
        self.assertIsNone(botmod._scope_note(ctx, str(GROUP)))
        ctx.application.bot_data["effort_by_target"] = {WS: "low"}
        ctx.application.bot_data["model_by_target"] = {WS: "sonnet"}
        self.assertEqual((botmod._model_for(ctx, cfg, WS), botmod._effort_for(ctx, cfg, WS)), ("sonnet", "low"))

    def test_status_line(self) -> None:
        ctx, cfg = self._ctx()
        self.assertIn(_("🛠 мастерская: свободна"), botmod._workshop_status(ctx, cfg))
        ctx.application.bot_data.update(workshop_run={"since": 0.0, "what": "поиск"}, lock_waiting={WS: 2})
        line = botmod._workshop_status(ctx, cfg)
        self.assertIn("поиск", line)
        self.assertIn("2", line)
        self.assertEqual(botmod._workshop_status(ctx, SimpleNamespace()), "")


class WorkshopDispatchTests(_Base):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.cfg.workshop_chat_key = WS
        self.cfg.primary_chat_id = 1
        self.ctx.bot.send_message = AsyncMock()

    def _forwarded(self) -> list[str]:
        return [c.args[1] for c in self.ctx.bot.send_message.await_args_list if c.args and c.args[0] == 1]

    async def test_background_result_forwarded_quietly(self) -> None:
        self.answer = "готово: нашёл 3 вакансии"
        await self.dispatch("Поиск", msg=_msg(thread=77), unattended=True)
        sent = self._forwarded()
        self.assertEqual(len(sent), 1)
        self.assertIn("нашёл 3 вакансии", sent[0])
        self.assertTrue(self.ctx.bot.send_message.await_args.kwargs["disable_notification"])

    async def test_owner_message_in_topic_not_forwarded(self) -> None:
        await self.dispatch("сделай", msg=_msg(thread=77))
        self.assertEqual(self._forwarded(), [])

    def _primary_calls(self):
        return [c for c in self.ctx.bot.send_message.await_args_list if c.args and c.args[0] == 1]

    async def test_several_asks_each_with_buttons(self) -> None:
        # 17.12.2026: разбор задал четыре вопроса, кнопок не было ни у одного,
        # два дошли сырой меткой. Теперь первый под итогом, остальные своими
        # сообщениями в ответ на итог; карточек в теме по-прежнему нет.
        self.ctx.bot.send_message = AsyncMock(return_value=SimpleNamespace(message_id=900))
        self.answer = ("готово\n<<ASK: Отправлять? | да | нет>>\n<<ASK: Кому? | Маше | Саше>>\n"
                       "<<ASK: Когда? | сегодня | завтра>>\n<<ASK: Снять? | снять | оставить>>")
        sent_cards = []
        orig = botmod._send_ask_card

        async def card(*a, **kw):
            sent_cards.append(a)
            return await orig(*a, **kw)
        botmod._send_ask_card = card
        try:
            await self.dispatch("Наряд", msg=_msg(thread=77), unattended=True)
        finally:
            botmod._send_ask_card = orig
        self.assertEqual(sent_cards, [])
        calls = self._primary_calls()
        self.assertEqual(len(calls), 4)
        head = calls[0].args[1]
        self.assertTrue(head.endswith("❓ Отправлять?\n\n1. да\n2. нет"), head)
        self.assertNotIn("<<ASK", "".join(c.args[1] for c in calls))
        self.assertNotIn("Вопрос: ", "".join(c.args[1] for c in calls))
        self.assertNotIn("reply_parameters", calls[0].kwargs)
        self.assertEqual([c.args[1] for c in calls[1:]],
                         ["❓ Кому?\n\n1. Маше\n2. Саше", "❓ Когда?\n\n1. сегодня\n2. завтра",
                          "❓ Снять?\n\n1. снять\n2. оставить"])
        for c in calls:
            self.assertEqual([r[0].callback_data for r in c.kwargs["reply_markup"].inline_keyboard],
                             ["wsq:1", "wsq:2"])
            self.assertTrue(c.kwargs["disable_notification"])
        for c in calls[1:]:
            self.assertEqual(c.kwargs["reply_parameters"].message_id, 900)
        # В теме мастерской вопросы строками, сырых меток нет.
        topic = self.send_reply_text.await_args.args[2]
        self.assertIn(_("Вопрос: {question} ({options})").format(question="Снять?", options="снять; оставить"), topic)
        self.assertNotIn("<<ASK", topic)

    async def test_asks_over_limit_go_as_text_before_first(self) -> None:
        self.ctx.bot.send_message = AsyncMock(return_value=SimpleNamespace(message_id=900))
        self.answer = "готово\n" + "\n".join(f"<<ASK: В{i}? | да | нет>>" for i in range(1, 8))
        await self.dispatch("Наряд", msg=_msg(thread=77), unattended=True)
        calls = self._primary_calls()
        self.assertEqual(len(calls), botmod.WS_ASK_MAX)
        head = calls[0].args[1]
        self.assertIn(_("Вопрос: {question} ({options})").format(question="В6?", options="да; нет"), head)
        self.assertIn(_("Вопрос: {question} ({options})").format(question="В7?", options="да; нет"), head)
        self.assertTrue(head.endswith("❓ В1?\n\n1. да\n2. нет"), head)
        self.assertEqual(calls[-1].args[1], "❓ В5?\n\n1. да\n2. нет")

    async def test_too_long_ask_goes_as_text_others_keep_buttons(self) -> None:
        # Вопрос длиннее четверти предела кнопками не идёт: он строкой, влезшие с кнопками.
        self.cfg.telegram_text_limit = 800
        long_q = "Очень длинный вопрос " * 12
        self.answer = f"готово\n<<ASK: {long_q}? | да | нет>>\n<<ASK: Брать? | да | нет>>"
        await self.dispatch("Наряд", msg=_msg(thread=77), unattended=True)
        calls = self._primary_calls()
        self.assertEqual(len(calls), 1)
        head = calls[0].args[1]
        self.assertIn("Вопрос: Очень длинный вопрос", head)
        self.assertIn(_("\n… вопросы целиком в теме мастерской"), head)
        self.assertTrue(head.endswith("❓ Брать?\n\n1. да\n2. нет"), head)
        self.assertEqual([r[0].callback_data for r in calls[0].kwargs["reply_markup"].inline_keyboard],
                         ["wsq:1", "wsq:2"])

    async def test_too_long_ask_in_otklik_topic_points_to_otkliki(self) -> None:
        # Ревью 18.12.2026: вопросы темы откликов лежат в теме откликов, не в мастерской.
        self.cfg.otklik_chat_key = f"{GROUP}:78"
        self.cfg.telegram_text_limit = 800
        long_q = "Очень длинный вопрос " * 12
        self.answer = f"готово\n<<ASK: {long_q}? | да | нет>>\n<<ASK: Брать? | да | нет>>"
        await self.dispatch("Отклик", msg=_msg(thread=78), unattended=True)
        head = self._primary_calls()[0].args[1]
        self.assertIn(_("\n… вопросы целиком в теме откликов"), head)
        self.assertNotIn("теме мастерской", head)

    async def test_many_asks_keep_button_block_whole(self) -> None:
        # Ревью 18.12.2026: строки лишних вопросов вытесняли блок с кнопками, и
        # нажатие отвечало на чужой «❓» из текста итога.
        from claude_tg_bot.tg_cards import _ws_ask_parse
        self.ctx.bot.send_message = AsyncMock(return_value=SimpleNamespace(message_id=900))
        pad = "о" * 150
        self.answer = ("итог\n❓ Открытые вопросы недели\n1. первый пункт отчёта\n2. второй пункт отчёта\n"
                       + "\n".join(f"<<ASK: В{i} {pad}? | да {i} | нет {i}>>" for i in range(1, 13)))
        await self.dispatch("Наряд", msg=_msg(thread=77), unattended=True)
        calls = self._primary_calls()
        self.assertEqual(len(calls), botmod.WS_ASK_MAX)
        head = calls[0].args[1]
        self.assertEqual(_ws_ask_parse(head), (f"В1 {pad}?", {1: "да 1", 2: "нет 1"}))
        self.assertIn(_("\n… вопросы целиком в теме мастерской"), head)
        self.assertLessEqual(botmod.utf16_len(head), self.cfg.telegram_text_limit)

    async def test_summary_unconfirmed_followups_as_text(self) -> None:
        # Итог не подтверждён: номера сообщения нет, кнопке не на что сослаться.
        sent = []

        async def send(chat, text, **kw):
            sent.append((text, kw))
            if len(sent) == 1:
                raise RuntimeError("timeout")
            return SimpleNamespace(message_id=901)
        self.ctx.bot.send_message = AsyncMock(side_effect=send)
        self.answer = "готово\n<<ASK: Отправлять? | да | нет>>\n<<ASK: Кому? | Маше | Саше>>\n<<ASK: Когда? | сегодня | завтра>>"
        with patch.object(botmod, "is_unconfirmed", lambda e: True):
            await self.dispatch("Наряд", msg=_msg(thread=77), unattended=True)
        self.assertEqual(len(sent), 2)
        self.assertEqual(sent[1][0], "\n".join(
            _("Вопрос: {question} ({options})").format(question=q, options=o)
            for q, o in (("Кому?", "Маше; Саше"), ("Когда?", "сегодня; завтра"))))
        self.assertNotIn("reply_markup", sent[1][1])

    async def test_followup_waits_out_flood_pause(self) -> None:
        from telegram.error import RetryAfter
        sent = []

        async def send(chat, text, **kw):
            sent.append((text, kw))
            if len(sent) == 2:
                raise RetryAfter(1)
            return SimpleNamespace(message_id=900)
        self.ctx.bot.send_message = AsyncMock(side_effect=send)
        self.answer = "готово\n<<ASK: Отправлять? | да | нет>>\n<<ASK: Кому? | Маше | Саше>>"
        with patch("claude_tg_bot.replies.asyncio.sleep", AsyncMock()):
            await self.dispatch("Наряд", msg=_msg(thread=77), unattended=True)
        self.assertEqual([t for t, _kw in sent[1:]], ["❓ Кому?\n\n1. Маше\n2. Саше"] * 2)
        self.assertIn("reply_markup", sent[-1][1])

    async def test_followup_ask_fails_falls_back_to_text(self) -> None:
        sent = []

        async def send(chat, text, **kw):
            sent.append((text, kw))
            if text.startswith("❓ Кому?") and "reply_markup" in kw:
                raise RuntimeError("Bad Request: кнопки не приняты")
            return SimpleNamespace(message_id=900)
        self.ctx.bot.send_message = AsyncMock(side_effect=send)
        self.answer = "готово\n<<ASK: Отправлять? | да | нет>>\n<<ASK: Кому? | Маше | Саше>>"
        await self.dispatch("Наряд", msg=_msg(thread=77), unattended=True)
        self.assertEqual(sent[-1][0], _("Вопрос: {question} ({options})").format(question="Кому?", options="Маше; Саше"))
        self.assertNotIn("reply_markup", sent[-1][1])

    async def test_summary_not_sent_no_followups(self) -> None:
        sent = []

        async def send(chat, text, **kw):
            sent.append(text)
            if len(sent) == 1:
                raise RuntimeError("Bad Request: message is too long")
            return SimpleNamespace(message_id=901)
        self.ctx.bot.send_message = AsyncMock(side_effect=send)
        self.answer = "готово\n<<ASK: Отправлять? | да | нет>>\n<<ASK: Кому? | Маше | Саше>>"
        await self.dispatch("Наряд", msg=_msg(thread=77), unattended=True)
        self.assertEqual(len(sent), 2)
        self.assertIn(_("{head}: итог рана не переслался в личку, он в теме").format(head=_("🛠 Мастерская")), sent[1])

    async def test_followup_pick_carries_summary_and_own_question(self) -> None:
        parent = _msg("готово: два письма, файл jobs/y.answer.md\n\n❓ Отправлять?\n\n1. да\n2. нет",
                      chat_id=1, chat=SimpleNamespace(id=1), message_id=900)
        card = _msg("❓ Кому?\n\n1. Маше\n2. Саше", chat_id=1, chat=SimpleNamespace(id=1), message_id=901,
                    reply_to_message=parent, date=datetime(2026, 12, 18, 9, 0, tzinfo=timezone.utc))
        q = self.query("wsq:2", card)
        self.answer = "ок"
        await botmod.on_workshop_ask_pick(self.cb_update(q), self.ctx)
        prompt = self.runs[-1]["prompt"]
        self.assertIn("jobs/y.answer.md", prompt)
        self.assertIn(_("[Ответ на вопрос «{question}»]: {answer}").format(question="Кому?", answer="Саше"), prompt)
        self.assertNotIn("[Ответ на вопрос «Отправлять?»]", prompt)
        self.assertIn("другие вопросы итога ждут своих нажатий", prompt)
        self.assertLess(prompt.index("```"), prompt.index("jobs/y.answer.md"))
        card.reply_text.assert_any_await("→ Саше", disable_notification=True, do_quote=True)
        # Нажатие под самим итогом (первый вопрос) второго не отвечает и своё принимает.
        q1 = self.query("wsq:1", parent)
        await botmod.on_workshop_ask_pick(self.cb_update(q1), self.ctx)
        self.assertIn(_("[Ответ на вопрос «{question}»]: {answer}").format(question="Отправлять?", answer="да"),
                      self.runs[-1]["prompt"])

    async def test_third_ask_outside_workshop_goes_as_text(self) -> None:
        # Обычный разговор: два вопроса карточками, третий строкой, а не сырой меткой.
        cards = []

        async def card(ctx, update, chat_key, ask, **kw):
            cards.append(ask)
            return f"c{len(cards)}"
        botmod._send_ask_card, orig = card, botmod._send_ask_card
        try:
            self.answer = "итог\n<<ASK: A? | 1 | 2>>\n<<ASK: B? | 3 | 4>>\n<<ASK: C? | 5 | 6>>"
            await self.dispatch("вопрос")
        finally:
            botmod._send_ask_card = orig
        self.assertEqual([a[0] for a in cards], ["A?", "B?"])
        text = self.send_reply_text.await_args.args[2]
        self.assertNotIn("<<ASK", text)
        self.assertTrue(text.endswith(_("Вопрос: {question} ({options})").format(question="C?", options="5; 6")), text)

    async def test_otklik_topic_asks_as_buttons(self) -> None:
        # Слова Ивана 18.12.2026 («Почему нету кнопок?»): вопрос рана откликов
        # в личке кнопками, как у мастерской; второй своим сообщением.
        self.cfg.otklik_chat_key = f"{GROUP}:78"
        self.answer = "сбой отправки\n<<ASK: Повторить? | да | нет>>\n<<ASK: Кому? | Маше | Саше>>"
        await self.dispatch("Отклик", msg=_msg(thread=78), unattended=True)
        calls = self._primary_calls()
        self.assertEqual(len(calls), 2)
        self.assertTrue(calls[0].args[1].endswith("❓ Повторить?\n\n1. да\n2. нет"), calls[0].args[1])
        self.assertNotIn("Вопрос: ", calls[0].args[1])
        rows = calls[0].kwargs["reply_markup"].inline_keyboard
        self.assertEqual([r[0].callback_data for r in rows], ["wsq:1", "wsq:2"])
        self.assertIn("❓ Кому?", calls[1].args[1])
        self.assertIn("reply_markup", calls[1].kwargs)

    async def test_ask_buttons_under_forward(self) -> None:
        # Слова Ивана 02.12.2026: вопрос мастерской в личке кнопками под итогом.
        self.answer = "готово: письмо Маше готово\n<<ASK: Написать Маше? | Пиши Маше | Не надо>>"
        await self.dispatch("Наряд", msg=_msg(thread=77), unattended=True)
        text = self._forwarded()[0]
        self.assertTrue(text.endswith("❓ Написать Маше?\n\n1. Пиши Маше\n2. Не надо"), text)
        self.assertNotIn("Вопрос: ", text)
        rows = self.ctx.bot.send_message.await_args.kwargs["reply_markup"].inline_keyboard
        self.assertEqual([r[0].callback_data for r in rows], ["wsq:1", "wsq:2"])

    async def test_ask_pick_goes_to_primary_with_context(self) -> None:
        self.answer = "готово: письмо Маше готово, файл jobs/x.answer.md\n<<ASK: Написать Маше? | Пиши Маше | Не надо>>"
        await self.dispatch("Наряд", msg=_msg(thread=77), unattended=True)
        forwarded = self._forwarded()[0]
        card = _msg(forwarded, chat_id=1, chat=SimpleNamespace(id=1), message_id=500,
                    date=datetime(2026, 12, 2, 17, 0, tzinfo=timezone.utc))
        q = self.query("wsq:1", card)
        self.answer = "ок, ставлю карточку"
        await botmod.on_workshop_ask_pick(self.cb_update(q), self.ctx)
        prompt = self.runs[-1]["prompt"]
        self.assertIn(_("[Ответ на вопрос «{question}»]: {answer}").format(question="Написать Маше?",
                                                                          answer="Пиши Маше"), prompt)
        self.assertIn("jobs/x.answer.md", prompt)
        # Вопрос и вариант внутри ограждения: Свод не закрепит личку за заказчиком.
        self.assertLess(prompt.index("```"), prompt.index("[Ответ на вопрос «Написать Маше?»]"))
        self.assertTrue(prompt.rstrip().endswith("```"))
        self.assertIn("не «ок» на отправку", prompt)
        self.assertEqual(self.runs[-1]["kw"].get("show_chat_key"), "")
        q.edit_message_reply_markup.assert_awaited()          # кнопки сняты
        card.reply_text.assert_any_await("→ Пиши Маше", disable_notification=True, do_quote=True)
        # Второе нажатие той же карточки хода не даёт.
        runs = len(self.runs)
        q2 = self.query("wsq:2", card)
        await botmod.on_workshop_ask_pick(self.cb_update(q2), self.ctx)
        self.assertEqual(len(self.runs), runs)
        self.assertEqual(_("Ответ на этот вопрос уже принят."), q2.answer.await_args.args[0])

    async def test_ask_pick_joins_turn_pack_when_busy(self) -> None:
        # Личка занята: нажатие встаёт в пачку хода, как текст Ивана, и
        # снимается /cancel вместе с ней (ревью 02.12.2026).
        card = _msg("итог\n\n❓ Брать?\n\n1. да\n2. нет", chat_id=1, chat=SimpleNamespace(id=1), message_id=503,
                    date=datetime(2026, 12, 2, 17, 0, tzinfo=timezone.utc))
        lock = botmod._chat_lock(self.ctx, "1")
        await lock.acquire()
        task = asyncio.ensure_future(botmod.on_workshop_ask_pick(self.cb_update(self.query("wsq:2", card)), self.ctx))
        for _i in range(20):
            await asyncio.sleep(0)
        pack = botmod._turn_packs(self.ctx).get("1")
        self.assertIsNotNone(pack)
        self.assertIn("[Ответ на вопрос «Брать?»]: нет", pack.items[0].text)
        lock.release()
        await task
        self.assertIn("[Ответ на вопрос «Брать?»]: нет", self.runs[-1]["prompt"])

    async def test_ask_pick_refused_without_question(self) -> None:
        card = _msg("просто текст", chat_id=1, chat=SimpleNamespace(id=1), message_id=501)
        q = self.query("wsq:1", card)
        await botmod.on_workshop_ask_pick(self.cb_update(q), self.ctx)
        self.assertEqual(self.runs, [])
        self.assertTrue(q.answer.await_args.kwargs.get("show_alert"))
        # Не в личке: тоже отказ.
        card2 = _msg("x\n❓ Вопрос?\n\n1. да", chat_id=GROUP, chat=SimpleNamespace(id=GROUP), message_id=502)
        await botmod.on_workshop_ask_pick(self.cb_update(self.query("wsq:1", card2)), self.ctx)
        self.assertEqual(self.runs, [])

    async def test_show_key_passed_to_run(self) -> None:
        await self.dispatch("Наряд", msg=_msg(thread=77), unattended=True)
        self.assertEqual(self.runs[-1]["kw"]["show_chat_key"], "1")
        await self.dispatch("x")
        self.assertEqual(self.runs[-1]["kw"]["show_chat_key"], "")


class WorkshopRestartTests(unittest.IsolatedAsyncioTestCase):
    async def test_first_step_refuses_only_workshop(self) -> None:
        cfg = SimpleNamespace(workshop_chat_key=WS, primary_chat_id=1, state_dir=Path(tempfile.mkdtemp()))
        lock = asyncio.Lock()
        await lock.acquire()
        app = SimpleNamespace(bot_data={"cfg": cfg, "chat_locks": {WS: lock}, "active_work": 0})
        self.assertTrue(botmod._background_busy(app))
        app.bot_data["draining_keys"] = {WS}
        impl = AsyncMock(return_value=None)
        orig = botmod._dispatch_to_claude_impl
        botmod._dispatch_to_claude_impl = impl
        try:
            def upd(thread):
                m = _msg(thread=thread)
                return SimpleNamespace(update_id=1, message=m, effective_message=m, callback_query=None,
                                       effective_chat=SimpleNamespace(id=GROUP, type="supergroup"),
                                       effective_user=SimpleNamespace(id=7))
            ctx = SimpleNamespace(application=app)
            refused = await botmod._dispatch_to_claude(upd(77), ctx, "x", send_voice_reply=False)
            await botmod._dispatch_to_claude(upd(None), ctx, "y", send_voice_reply=False)
        finally:
            botmod._dispatch_to_claude_impl = orig
        self.assertTrue(refused)
        self.assertEqual(impl.await_count, 1)  # прошла только личка
        lock.release()
        self.assertFalse(botmod._background_busy(app))


class WorkshopCardTests(unittest.TestCase):
    def test_card_shown_in_private_chat_with_origin(self) -> None:
        async def go():
            registry = approval.ApprovalRegistry()
            pending = registry.create("mcp__telegram__send_message", {"chat_id": "@hr", "message": "hi"},
                                      session_id="sid", target_chat_id=1, origin_key=WS)
            bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=5)))
            await approval.send_approval_request(
                SimpleNamespace(bot=bot), SimpleNamespace(primary_chat_id=1, state_dir=Path(tempfile.mkdtemp())),
                pending)
            return bot.send_message.call_args.kwargs
        kw = asyncio.run(go())
        self.assertEqual(kw["chat_id"], 1)
        self.assertIn(_("🛠 <b>Мастерская</b>"), kw["text"])


if __name__ == "__main__":
    unittest.main()


class CostFooterTests(unittest.TestCase):
    """Слова Ивана 03.12.2026: строка расхода только при большом контексте,
    когда пора решать про /reset; ни цена ответа, ни пометка модели повода не дают."""

    def _send(self, cost, model_note="", ctx_tokens=0, warn_tokens=200_000, warn_reset=True):
        from claude_tg_bot import replies
        cfg = SimpleNamespace(show_cost_footer=True, context_warn_tokens=warn_tokens)
        result = SimpleNamespace(session_cost_usd=5.0, cost_usd=cost, context_tokens=ctx_tokens, context_max=0,
                                 compacted=0)
        msg = SimpleNamespace(reply_text=AsyncMock())
        asyncio.run(replies.send_cost_footer(cfg, SimpleNamespace(message=msg), result, model_note,
                                             warn_reset=warn_reset))
        return msg.reply_text.await_args.args[0] if msg.reply_text.await_count else None

    def test_only_with_big_context(self) -> None:
        # 29.11.2026: «🤖 opus 📌» лички давал строку после 31 хода из 91, 29 дешевле 1 $.
        self.assertIsNone(self._send(3.5, ctx_tokens=150_000))
        self.assertIsNone(self._send(0.4, model_note="🤖 opus 📌", ctx_tokens=150_000))
        self.assertIsNone(self._send(0.4, model_note="задача ≈$2", ctx_tokens=199_999))
        line = self._send(0.4, model_note="🤖 opus 📌", ctx_tokens=230_000)
        self.assertIn("🧠 контекст 230k", line)
        self.assertIn("🤖 opus 📌", line)
        self.assertIn("/reset", line)

    def test_autocompact_topic_without_reset_hint(self) -> None:
        # Тема с автосжатием (личка, решение Ивана 21.10.2026): строка есть, совета нет.
        line = self._send(0.4, ctx_tokens=230_000, warn_reset=False)
        self.assertIn("🧠 контекст 230k", line)
        self.assertNotIn("/reset", line)

    def test_zero_threshold_every_answer(self) -> None:
        line = self._send(0.01, ctx_tokens=5_000, warn_tokens=0)
        self.assertIn("💸", line)
        self.assertNotIn("/reset", line)

    def test_day_sum(self) -> None:
        from claude_tg_bot.overrides import PersistentDict
        with tempfile.TemporaryDirectory() as d:
            days = PersistentDict(Path(d) / "c.json")
            ctx = SimpleNamespace(application=SimpleNamespace(bot_data={"cost_by_day": days}))
            botmod._cost_day_add(ctx, 1.25)
            botmod._cost_day_add(ctx, 0.5)
            self.assertIn("$1.75", botmod._cost_day_line(ctx))


class AgentRoleTests(unittest.TestCase):
    """Проект Домового 22.10.2026, добавка А: в чатах Домового субагент только с ролью цены."""

    cfg = SimpleNamespace(agent_role_chat_keys=frozenset({"1", WS}))

    def test_rules(self) -> None:
        ok = approval._agent_role_refusal
        self.assertIsNone(ok(self.cfg, "1", {"subagent_type": "scout"}))
        self.assertIsNone(ok(self.cfg, "1", {"subagent_type": "worker"}))
        self.assertIsNone(ok(self.cfg, WS, {"subagent_type": "general-purpose", "model": "opus", "effort": "high"}))
        self.assertIn("fork", ok(self.cfg, "1", {"subagent_type": "fork"}))
        self.assertIn("model", ok(self.cfg, "1", {"subagent_type": "general-purpose", "model": "sonnet"}))
        self.assertIn("model", ok(self.cfg, "1", {"prompt": "x"}))  # без типа это general-purpose
        self.assertIsNone(ok(self.cfg, "-5:9", {"subagent_type": "fork"}))  # другие чаты как раньше
        self.assertIsNone(ok(SimpleNamespace(), "1", {"subagent_type": "fork"}))

    def test_hook_matches_agent_tools(self) -> None:
        import json
        root = Path(__file__).resolve().parents[1]
        # Рабочий файл и пример для открытой копии (в ней лежит только пример).
        paths = [p for p in (root / "config" / "claude-hook-settings.json",
                             root / "public" / "claude-hook-settings.example.json",
                             root / "config" / "claude-hook-settings.example.json") if p.exists()]
        self.assertTrue(paths)
        for path in paths:
            matcher = json.loads(path.read_text())["hooks"]["PreToolUse"][0]["matcher"]
            self.assertIn("Agent", matcher.split("|"), path.name)
            self.assertIn("Task", matcher.split("|"), path.name)


class AskCardTests(_Base):
    """1.5: один вопрос, одна живая карточка; срок кнопок 12 часов."""

    async def test_repeat_question_retires_old_card(self) -> None:
        self.ctx.bot.edit_message_text = AsyncMock()
        msg = _msg()
        msg.reply_text = AsyncMock(side_effect=[SimpleNamespace(chat_id=GROUP, message_id=101),
                                                SimpleNamespace(chat_id=GROUP, message_id=102)])
        upd = SimpleNamespace(message=msg)
        for _ in range(2):
            await botmod._send_ask_card(self.ctx, upd, str(GROUP), ("Отправлять?", ["да", "нет"]),
                                        permission_mode="bypassPermissions", epoch=0)
        pending = self.bot_data["ask_options"]
        self.assertEqual({v["msg"][1] for v in pending.values()}, {102})
        # Старая карточка правится на месте, без отдельного сообщения (29.10.2026).
        self.ctx.bot.edit_message_text.assert_awaited_once()
        self.assertEqual(self.ctx.bot.edit_message_text.await_args.kwargs["message_id"], 101)

    async def test_old_card_expires(self) -> None:
        pending = self.bot_data.setdefault("ask_options", {})
        pending["tok"] = {"chat_key": str(GROUP), "answer": "да", "question": "q", "card": "c", "at": 0.0,
                          "permission_mode": "bypassPermissions", "epoch": 0}
        query = SimpleNamespace(data="ask:tok", answer=AsyncMock(), edit_message_reply_markup=AsyncMock(),
                                message=_msg())
        upd = SimpleNamespace(callback_query=query, effective_user=SimpleNamespace(id=7),
                              effective_chat=SimpleNamespace(id=GROUP, type="supergroup"))
        await botmod.on_ask_pick(upd, self.ctx)
        self.assertEqual(_("Ответ не принят: вопрос устарел (старше 12 часов, заменён новым, бот "
                           "перезапускался) или на него уже ответили. Если нужно, напиши ответ текстом."),
                         query.answer.await_args.args[0])
        self.assertEqual(self.runs, [])


class WorkshopOtklikFreshTests(unittest.TestCase):
    """Разбор 22.10.2026, решение Ивана: ✅ в мастерской свежей сессией, модель та же."""

    def _press(self, source: str, at_jobs=None):
        from claude_tg_bot import otklik, tg_otklik
        with tempfile.TemporaryDirectory() as d:
            base = otklik.otklik_dir(Path(d))
            rec = otklik.new_record("Acme", "почта", "Hello")
            rec.update(chat_id=1, message_id=10, source=source)
            otklik.save(base, rec)
            cfg = SimpleNamespace(allowed_user_ids={7}, state_dir=Path(d), workshop_chat_key=WS)
            query = SimpleNamespace(data=f"otk:{rec['id']}:{rec['sha']}:0:o",
                                    message=SimpleNamespace(message_id=10, chat_id=1, text=otklik.render(rec),
                                                            reply_markup=tg_otklik._otklik_markup(rec)),
                                    answer=AsyncMock(), edit_message_text=AsyncMock(),
                                    edit_message_reply_markup=AsyncMock())
            update = SimpleNamespace(callback_query=query, update_id=1, effective_user=SimpleNamespace(id=7))
            ctx = SimpleNamespace(application=SimpleNamespace(bot_data={"cfg": cfg, "at_jobs": at_jobs}),
                                  bot=SimpleNamespace(edit_message_text=AsyncMock()))
            dispatch = AsyncMock(return_value=None)
            orig_d, orig_u, orig_s = botmod._dispatch_to_claude, botmod.Update, botmod._synthetic_update
            botmod._dispatch_to_claude, botmod.Update = dispatch, (lambda **kw: kw)
            botmod._synthetic_update = lambda *a: "synthetic"
            try:
                asyncio.run(botmod.on_otklik_pick(update, ctx))
            finally:
                botmod._dispatch_to_claude, botmod.Update, botmod._synthetic_update = orig_d, orig_u, orig_s
            return dispatch.call_args

    def test_workshop_source_runs_fresh(self) -> None:
        call = self._press(WS)
        self.assertTrue(call.kwargs["fresh"]())
        self.assertEqual(call.args[0], "synthetic")

    def test_private_source_keeps_session(self) -> None:
        self.assertFalse(self._press("1").kwargs["fresh"]())

    def test_pending_limit_retry_keeps_session(self) -> None:
        # Ревью 23.10.2026: повтор после лимита продолжит сессию темы, ✅ её не сносит.
        import json
        jobs = SimpleNamespace(data={"j1": {"v": json.dumps({"chat_key": WS, "limit_retry": 1})}})
        self.assertFalse(self._press(WS, jobs).kwargs["fresh"]())
        other = SimpleNamespace(data={"j1": {"v": json.dumps({"chat_key": "1", "limit_retry": 1})}})
        self.assertTrue(self._press(WS, other).kwargs["fresh"]())


class ExcerptTests(unittest.TestCase):
    def test_long_quote_keeps_question_at_end(self) -> None:
        # Свайп на длинный итог: вопрос в конце не теряется (02.12.2026).
        from claude_tg_bot.replies import excerpt
        text = "начало " + "x" * 2000 + "\nВопрос: Отправлять? (да; нет)"
        out = excerpt(text, 1000, 400)
        self.assertTrue(out.startswith("начало " + "x" * 993))   # начало целиком, как до правки
        self.assertTrue(out.endswith("Вопрос: Отправлять? (да; нет)"))
        self.assertLessEqual(len(out), 1403)
        self.assertEqual(excerpt("коротко", 1000, 400), "коротко")
