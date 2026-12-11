"""Normal group onboarding with fictional accounts and no Telegram traffic."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from santa_bot.app import BotApp
from santa_bot.store import Store
from santa_bot.telegram import ApiError, TelegramClient
from tools.demo import Conversation, LocalTransport


class GroupDraftTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "santa.sqlite"
        self.store = Store(self.path)
        self.addCleanup(self.store.close)
        self.transport = LocalTransport()
        self.use_transport()

    def use_transport(self):
        self.app = BotApp(self.store, self.transport, "LocalSantaDemoBot", clock=lambda: 1000 + self.ui.n * 2)
        self.ui = Conversation(self.app)

    def test_member_prepares_in_private_then_publishes_exactly_one_card(self):
        self.ui.send(102, "Лера", "/santa", group=True)
        draft = self.store.list_games(102)[0]
        self.assertEqual(draft.publication, "draft")
        setup, = self.transport.sent
        self.assertEqual(setup["to"], -123)
        self.assertEqual(setup["keyboard"][0][0]["text"], "Открыть настройки")
        self.assertNotIn(draft.invite_token, str(setup))
        self.ui.send(102, "Лера", f"/start setup_{draft.id}")
        self.ui.press(102, "Лера", f"budget:{draft.id}")
        self.ui.send(102, "Лера", "2000 ₽")
        self.ui.press(102, "Лера", f"handoff:{draft.id}")
        self.ui.send(102, "Лера", "31.12.2026")
        self.use_transport()  # A restart does not lose the saved draft/rules.
        self.ui.send(102, "Лера", f"/start setup_{draft.id}")
        self.assertIn("2000 ₽", self.transport.sent[-1]["text"])
        self.assertIn("31.12.2026", self.transport.sent[-1]["text"])
        self.ui.press(102, "Лера", f"publish:{draft.id}")
        self.ui.press(102, "Лера", f"publish:{draft.id}")
        self.ui.send(102, "Лера", "/santa", group=True)
        group = [m for m in self.transport.sent if m["to"] == -123 and m.get("photo") == "invite"]
        self.assertEqual(len(group), 1)
        self.assertEqual(group[0]["photo"], "invite")
        self.assertIn("Организатор: Лера", group[0]["text"])
        self.ui.send(103, "Максим", "/start g_" + draft.invite_token)
        self.assertIn("2000 ₽", self.transport.sent[-1]["text"])
        self.ui.press(103, "Максим", "j:" + draft.invite_token)
        self.assertEqual(self.store.list_games(103)[0].owner_id, 102)

    def test_santa_does_not_attempt_unsolicited_dm_and_links_to_private_setup(self):
        class NoDM(LocalTransport):
            def send(self, chat_id, text, keyboard=None, *, protect=False):
                if chat_id == 102 and not self.started:
                    raise ApiError(403)
                return super().send(chat_id, text, keyboard, protect=protect)
            started = False

        self.transport = NoDM()
        self.use_transport()
        self.ui.send(102, "Лера", "/santa", group=True)
        msg, = self.transport.sent
        self.assertEqual(msg["to"], -123)
        link = msg["keyboard"][0][0]
        self.assertEqual(link["text"], "Открыть настройки")
        self.assertNotIn("photo", msg)
        self.transport.started = True
        self.ui.send(102, "Лера", "/start " + link["url"].split("?start=")[1])
        self.assertIn("Настройка игры", self.transport.sent[-1]["text"])

    def test_group_add_sends_one_illustrated_welcome_and_never_opens_draft(self):
        chat = {"id": -123, "type": "supergroup", "title": "Друзья"}
        self.app.handle({"my_chat_member": {"chat": chat, "old_chat_member": {"status": "left"},
                                            "new_chat_member": {"status": "member"}}})
        self.ui.send(102, "Лера", "/start@LocalSantaDemoBot santagroup", group=True)
        self.app.handle({"my_chat_member": {"chat": chat, "old_chat_member": {"status": "member"},
                                            "new_chat_member": {"status": "administrator"}}})
        self.app.handle({"message": {"chat": chat, "new_chat_members": [{"id": 103, "first_name": "Максим"}]}})
        welcome, = self.transport.sent
        self.assertEqual(welcome["to"], chat["id"])
        self.assertEqual(welcome["photo"], "invite")
        self.assertIn("/santa", welcome["text"])
        self.assertEqual(welcome["keyboard"][0][0]["callback_data"], "group_setup")
        self.assertEqual(self.store.list_games(102), [])

    def test_welcome_button_replies_only_to_first_clicker(self):
        private_events = []
        self.transport.send_ephemeral_group_setup = lambda *args: private_events.append(args)
        self.ui.press(102, "Лера", "group_setup", group=True)
        self.ui.press(103, "Максим", "group_setup", group=True)
        draft, = self.store.list_games(102)
        self.assertEqual(self.store.list_games(103), [])
        self.assertEqual(self.transport.sent, [])  # No public response or unsolicited DM.
        event, = private_events
        self.assertEqual(event[:2], (-123, str(self.ui.n - 1)))
        link = event[3][0][0]["url"].split("?start=")[1]
        self.assertEqual(link, f"setup_{draft.id}")
        self.assertIn("Игру уже настраивают", self.transport.answers[-1][1])
        self.ui.send(103, "Максим", "/start " + link)
        self.assertNotIn("Настройка игры", self.transport.sent[-1]["text"])
        self.ui.send(102, "Лера", "/start " + link)
        self.assertIn("Настройка игры", self.transport.sent[-1]["text"])

    def test_ephemeral_failure_does_not_send_public_or_private_messages(self):
        with patch.object(self.transport, "send_ephemeral_group_setup", create=True, side_effect=ApiError(400)):
            self.ui.press(102, "Лера", "group_setup", group=True)
        self.assertEqual(self.transport.sent, [])
        self.assertIn("/santa", self.transport.answers[-1][1])
        self.assertEqual(self.store.list_games(102)[0].publication, "draft")

    def test_ephemeral_transport_sends_only_one_callback_bound_request(self):
        client = TelegramClient("1234567:" + "x" * 36)
        keyboard = [[{"text": "Открыть настройки", "url": "https://t.me/LocalSantaDemoBot?start=setup_1"}]]
        with patch.object(client, "_call", return_value={"ephemeral_message_id": 88}) as call:
            self.assertEqual(client.send_ephemeral_group_setup(-123, "test-click", "Настройка", keyboard),
                             {"ephemeral_message_id": 88})
        call.assert_called_once_with("sendMessage", {"chat_id": -123, "text": "Настройка",
                                     "link_preview_options": {"is_disabled": True},
                                     "reply_markup": {"inline_keyboard": keyboard},
                                     "ephemeral_message_parameters": {"callback_query_id": "test-click"}})

    def test_group_access_uses_invite_without_any_membership_lookup(self):
        class NoBotAdmin(LocalTransport):
            def is_bot_group_admin(self, group_id):
                raise AssertionError("Group setup, publication and joining must work without bot admin")

            def is_member(self, group_id, user_id):
                raise AssertionError("Invitation replaces group-membership lookup")

        self.transport = NoBotAdmin(admins=(), members=())
        self.use_transport()
        self.ui.send(102, "Лера", "/santa", group=True)
        draft = self.store.list_games(102)[0]
        self.ui.send(102, "Лера", f"/start setup_{draft.id}")
        self.ui.press(102, "Лера", f"publish:{draft.id}")
        self.assertEqual(self.store.list_games(102)[0].publication, "live")
        self.ui.send(103, "Лера", "/start g_" + draft.invite_token)
        self.ui.press(103, "Лера", "j:" + draft.invite_token)
        self.ui.send(103, "Лера", "Максим")
        self.assertEqual(self.store.list_games(103)[0].id, draft.id)

    def test_group_admin_can_clear_draft_but_not_published_game(self):
        self.ui.send(102, "Лера", "/santa", group=True)
        self.ui.send(101, "Саша", "/santa_reset", group=True)
        self.assertFalse(self.store.list_games(102))
        self.ui.send(103, "Максим", "/santa", group=True)
        game = self.store.list_games(103)[0]
        self.ui.press(103, "Максим", f"publish:{game.id}")
        self.ui.send(101, "Саша", "/santa_reset", group=True)
        self.assertEqual(self.store.list_games(103)[0].publication, "live")

    def test_before_publication_there_is_no_joinable_invitation(self):
        self.ui.send(102, "Лера", "/santa", group=True)
        g = self.store.list_games(102)[0]
        self.ui.send(103, "Максим", f"/start setup_{g.id}")
        self.assertNotIn("Настройка игры", self.transport.sent[-1]["text"])
        self.ui.send(103, "Максим", "/start g_" + g.invite_token)
        self.assertFalse(self.store.list_games(103))
        self.assertNotIn("Участвовать", str(self.transport.sent[-1]["keyboard"]))

    def test_uncertain_publication_is_not_resent_without_owner_review(self):
        class Unconfirmed(LocalTransport):
            def send_rich(self, chat_id, *args, **kwargs):
                if chat_id == -123 and kwargs.get("photo"):
                    super().send_rich(chat_id, *args, **kwargs)
                    raise ApiError(0)
                return super().send_rich(chat_id, *args, **kwargs)

        self.transport = Unconfirmed()
        self.use_transport()
        self.ui.send(102, "Лера", "/santa", group=True)
        g = self.store.list_games(102)[0]
        self.ui.press(102, "Лера", f"publish:{g.id}")
        self.assertEqual(self.store.list_games(102)[0].publication, "publishing")
        self.ui.press(102, "Лера", f"publish:{g.id}")
        self.assertEqual(len([m for m in self.transport.sent if m["to"] < 0 and m.get("photo") == "invite"]), 1)
        self.ui.press(102, "Лера", f"post_found:{g.id}")
        self.assertEqual(self.store.list_games(102)[0].publication, "live")
