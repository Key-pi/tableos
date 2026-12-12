"""Sign-up in the platform bot (PQ-045, step 3; owner 2026-12-12): the dialog,
the token deleted from the chat, Admin for one's own businesses, the
platform owner's «Разрешить» / «Отклонить», and the bot service polling the
platform bot in the first process only."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from asgiref.sync import async_to_sync
from django.test import TestCase, override_settings

from apps.partners.models import BusinessRequest, Partner
from apps.users.models import AdminLoginLink
from bot.handlers import platform_signup as signup
from bot.supervisor import BotSupervisor
from core.i18n import texts
from tests.apps.tables.test_reservation_guest import Sent
from tests.bot.test_supervisor import FakeBot

TOKEN = "444444444:AAEkavakavakavakavakavakavakavaka"
SECOND_TOKEN = "555555555:AAEsecondsecondsecondsecondsecond"
APPLICANT_TG = 7720001
STRANGER_TG = 7720002
PLATFORM_TG = 7729999
PLATFORM_TOKEN = "666666666:AAEplatformplatformplatformplatfo"


def person(telegram_id=APPLICANT_TG, language="ru"):
    return SimpleNamespace(id=telegram_id, first_name="Оля", last_name="Коваль",
                           language_code=language, username=None)


def message(text, telegram_id=APPLICANT_TG):
    return SimpleNamespace(text=text, from_user=person(telegram_id), answer=AsyncMock(),
                           delete=AsyncMock())


def callback(data, telegram_id=APPLICANT_TG, html_text="<b>Заявка</b>"):
    reply = SimpleNamespace(answer=AsyncMock(), edit_text=AsyncMock(), html_text=html_text)
    return SimpleNamespace(data=data, from_user=person(telegram_id), message=reply,
                           answer=AsyncMock())


def buttons(markup):
    return [button for row in markup.inline_keyboard for button in row]


@override_settings(PLATFORM_BOT_TOKEN=PLATFORM_TOKEN, PLATFORM_OWNER_TELEGRAM_ID=PLATFORM_TG,
                   SELF_SIGNUP_BUSINESSES=1, WEBAPP_BASE_URL="https://shop.example.com")
class SignUpDialogTests(TestCase):
    def setUp(self):
        self.sent = Sent()
        patcher = patch("apps.notifications.services._send_telegram_messages", new=self.sent)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.storage = MemoryStorage()
        self.bot = MagicMock(send_message=AsyncMock())

    def state(self, telegram_id=APPLICANT_TG):
        key = StorageKey(bot_id=1, chat_id=telegram_id, user_id=telegram_id)
        return FSMContext(storage=self.storage, key=key)

    def go(self, coroutine):
        with texts("ru"):
            return async_to_sync(lambda: coroutine)()

    def sign_up(self, name="Kava & Co", token=TOKEN, username="kava_shop_bot"):
        state = self.state()
        self.go(signup.new_business_handler(callback(signup.NEW), state))
        self.go(signup.name_handler(message(name), state))
        sent = message(token)
        with patch.object(signup, "fetch_bot_username", return_value=username), \
                self.captureOnCommitCallbacks(execute=True):
            self.go(signup.token_handler(sent, state, self.bot))
        return sent

    def test_the_start_screen(self):
        start = message("/start")
        self.go(signup.start_handler(start, self.state()))
        text, = start.answer.call_args.args
        self.assertIn("Botera Shop", text)
        self.assertEqual([button.callback_data for button
                          in buttons(start.answer.call_args.kwargs["reply_markup"])],
                         [signup.NEW])

    def test_the_whole_way_to_a_working_business(self):
        sent = self.sign_up()
        sent.delete.assert_awaited()  # the token left the chat
        text = sent.answer.call_args.args[0]
        self.assertIn("@kava_shop_bot", text)
        self.assertIn("Kava &amp; Co", text)  # escaped
        partner = Partner.objects.get()
        (admin,) = buttons(sent.answer.call_args.kwargs["reply_markup"])
        self.assertEqual(admin.callback_data, f"{signup.ADMIN_PREFIX}{partner.id.hex}")
        self.assertLessEqual(len(admin.callback_data.encode()), 64)
        self.assertIsNone(async_to_sync(self.state().get_state)())  # the dialog is over
        # The start screen now offers Admin of it.
        start = message("/start")
        self.go(signup.start_handler(start, self.state()))
        self.assertIn(admin.callback_data, [button.callback_data for button
                                            in buttons(start.answer.call_args.kwargs[
                                                "reply_markup"])])

    def test_a_wrong_token_asks_again(self):
        state = self.state()
        self.go(signup.new_business_handler(callback(signup.NEW), state))
        self.go(signup.name_handler(message("Kava"), state))
        wrong = message("not a token")
        self.go(signup.token_handler(wrong, state, self.bot))
        wrong.delete.assert_awaited()
        self.assertIn("токен", wrong.answer.call_args.args[0].lower())
        self.assertEqual(async_to_sync(state.get_state)(), signup.SignUpSteps.token.state)
        self.assertFalse(Partner.objects.exists())

    def test_admin_for_ones_own_business_only(self):
        self.sign_up()
        partner = Partner.objects.get()
        data = f"{signup.ADMIN_PREFIX}{partner.id.hex}"
        stranger = callback(data, telegram_id=STRANGER_TG)
        self.go(signup.admin_handler(stranger))
        self.assertTrue(stranger.answer.call_args.kwargs.get("show_alert"))
        self.assertFalse(AdminLoginLink.objects.exists())
        mine = callback(data)
        self.go(signup.admin_handler(mine))
        (button,) = buttons(mine.message.answer.call_args.kwargs["reply_markup"])
        self.assertTrue(button.url.startswith("https://shop.example.com/admin/enter/"))
        self.assertEqual(AdminLoginLink.objects.get().partner_id, partner.id)
        broken = callback(f"{signup.ADMIN_PREFIX}not-a-uuid")
        self.go(signup.admin_handler(broken))
        self.assertTrue(broken.answer.call_args.kwargs.get("show_alert"))

    def test_the_next_business_asks_the_platform_owner(self):
        self.sign_up()
        sent = self.sign_up(name="Kava Two", token=SECOND_TOKEN, username="kava_two_bot")
        self.assertIn("Заявка отправлена", sent.answer.call_args.args[0])
        request = BusinessRequest.objects.get()
        chat, text = self.bot.send_message.call_args.args
        self.assertEqual(chat, PLATFORM_TG)
        self.assertIn("@kava_two_bot", text)
        self.assertIn("Kava &amp; Co", text)  # what they own already
        allow, refuse = buttons(self.bot.send_message.call_args.kwargs["reply_markup"])
        self.assertEqual((allow.callback_data, refuse.callback_data),
                         (f"{signup.ALLOW_PREFIX}{request.pk.hex}",
                          f"{signup.REFUSE_PREFIX}{request.pk.hex}"))
        return request, allow.callback_data, refuse.callback_data

    def decide(self, data, telegram_id=PLATFORM_TG, username="kava_two_bot"):
        press = callback(data, telegram_id=telegram_id)
        self.bot.send_message.reset_mock()
        with patch.object(signup, "fetch_bot_username", return_value=username), \
                self.captureOnCommitCallbacks(execute=True):
            self.go(signup.decision_handler(press, self.bot))
        return press

    def test_the_platform_owner_allows(self):
        request, allow, _refuse = self.test_the_next_business_asks_the_platform_owner()
        stranger = self.decide(allow, telegram_id=APPLICANT_TG)
        self.assertTrue(stranger.answer.call_args.kwargs.get("show_alert"))
        self.assertEqual(Partner.objects.count(), 1)
        press = self.decide(allow)
        self.assertIn("Разрешено", press.message.edit_text.call_args.args[0])
        self.assertEqual(Partner.objects.count(), 2)
        chat, text = self.bot.send_message.call_args.args
        self.assertEqual(chat, APPLICANT_TG)
        self.assertIn("@kava_two_bot", text)
        again = self.decide(allow)
        self.assertTrue(again.answer.call_args.kwargs.get("show_alert"))

    def test_the_platform_owner_refuses(self):
        request, _allow, refuse = self.test_the_next_business_asks_the_platform_owner()
        press = self.decide(refuse)
        self.assertIn("Отклонено", press.message.edit_text.call_args.args[0])
        chat, text = self.bot.send_message.call_args.args
        self.assertEqual(chat, APPLICANT_TG)
        self.assertIn("отклонил", text)
        request.refresh_from_db()
        self.assertEqual(request.status, BusinessRequest.Status.REJECTED)

    def test_cancel(self):
        state = self.state()
        self.go(signup.new_business_handler(callback(signup.NEW), state))
        self.go(signup.cancel_handler(callback(signup.CANCEL), state))
        self.assertIsNone(async_to_sync(state.get_state)())

    @override_settings(LANGUAGE_CODE="uk")
    def test_in_the_persons_language(self):
        from bot.platform_bot import PersonLanguageMiddleware

        seen = []

        async def handler(event, data):
            from core.i18n import _

            seen.append(_("🚀 Подключить бизнес"))

        async def go():
            await PersonLanguageMiddleware()(handler, None,
                                             {"event_from_user": person(language="uk")})
            await PersonLanguageMiddleware()(handler, None,
                                             {"event_from_user": person(language="de")})

        with texts("ru"):
            async_to_sync(go)()
        self.assertEqual(seen, ["🚀 Підключити бізнес", "🚀 Підключити бізнес"])


class PlatformPollingTests(TestCase):
    """Only the first bot process polls the platform bot, and only when set."""

    def check(self, *, token=PLATFORM_TOKEN, shard=(0, 1)):
        made = []

        def factory(value):
            made.append(FakeBot(value))
            return made[-1]

        async def scenario():
            supervisor = BotSupervisor(shard_index=shard[0], shard_count=shard[1],
                                       bot_factory=FakeBot, platform_bot_factory=factory)
            with override_settings(PLATFORM_BOT_TOKEN=token):
                started = supervisor.start_platform_bot()
            await asyncio.sleep(0.05)
            self.finished = started and supervisor._platform_task.done()
            await supervisor.stop_platform_bot()
            return started

        started = async_to_sync(scenario)()
        return started, made

    def test_the_first_process_polls_it(self):
        started, made = self.check()
        self.assertTrue(started)
        self.assertEqual(made[0].token, PLATFORM_TOKEN)
        self.assertGreaterEqual(made[0].polls, 1)
        self.assertFalse(self.finished)  # keeps polling until the bots stop
        self.assertTrue(made[0].session.closed)

    def test_not_without_the_token_nor_in_other_processes(self):
        self.assertEqual(self.check(token=""), (False, []))
        self.assertEqual(self.check(shard=(1, 2)), (False, []))

    def test_a_refused_token_is_an_error_and_stops_only_it(self):
        FakeBot.behaviour = {PLATFORM_TOKEN: "unauthorized"}
        self.addCleanup(setattr, FakeBot, "behaviour", {})
        with self.assertLogs("bot.supervisor", level="ERROR") as logs:
            started, made = self.check()
        self.assertTrue(started)
        self.assertEqual(made[0].polls, 1)
        self.assertTrue(self.finished)  # stopped, not waiting to ask again
        self.assertIn("PLATFORM_BOT_TOKEN", "\n".join(logs.output))

    def test_updates_go_to_the_platform_dispatcher(self):
        from bot.platform_bot import platform_dispatcher

        supervisor = BotSupervisor(bot_factory=FakeBot)
        dispatcher = platform_dispatcher()
        with patch.object(dispatcher, "feed_update", AsyncMock(return_value=None)) as feed:
            async_to_sync(supervisor._handle_platform)(FakeBot(PLATFORM_TOKEN),
                                                       SimpleNamespace(update_id=1))
        feed.assert_awaited_once()

