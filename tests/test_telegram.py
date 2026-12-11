"""Offline Bot API, polling, cursor and scheduler contract tests. No network."""
import io
import json
import os
import tempfile
import subprocess
import sys
import threading
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import Mock, patch

from santa_bot.__main__ import clock_worker, main, single_worker_guard
from santa_bot.telegram import (ApiError, ConfigurationError, Cursor, LONG_POLL,
                                TelegramClient, bind_database_identity, identify, poll)

TOKEN = "1234567:" + "x" * 36


class Reply(io.BytesIO):
    def getcode(self):
        return 200


def response(payload):
    return Reply(json.dumps(payload).encode())


def error(code, **kwargs):
    return urllib.error.HTTPError(f"https://api.telegram.org/bot{TOKEN}/test", code,
                                  "private diagnostic", {}, response(kwargs))


class TelegramTests(unittest.TestCase):
    def setUp(self):
        self.opener = Mock()
        self.client = TelegramClient(TOKEN, opener=self.opener)

    def test_normal_transport_uses_fixed_https_origin_and_no_redirect_policy(self):
        from santa_bot.telegram import _NoRedirect, _API_METHODS
        from urllib.parse import urlsplit
        self.opener.open.return_value = response({"ok": True, "result": []})
        self.client.updates(None)
        outgoing = self.opener.open.call_args.args[0]
        target = urlsplit(outgoing.full_url)
        self.assertEqual((target.scheme, target.netloc, target.query, target.fragment),
                         ("https", "api.telegram.org", "", ""))
        self.assertIn(target.path.split("/")[-1], _API_METHODS)
        self.assertTrue(any(isinstance(h, _NoRedirect)
                            for h in TelegramClient(TOKEN)._opener.handlers))
        self.assertIsNone(_NoRedirect().redirect_request(None, None, None, None, None, None))

    def test_validate_secrets(self):
        for invalid in ("", "bot123:a", TOKEN + "/foo", "a" * 66, TOKEN + " "):
            with self.subTest(invalid=invalid[:3]), self.assertRaises(ConfigurationError):
                TelegramClient(invalid)
        self.assertNotIn(TOKEN, repr(self.client))

    def test_no_format_injection_or_link_previews(self):
        self.opener.open.return_value = response({"ok": True, "result": {"message_id": 12}})
        keyboard = [[{"text": "Играть", "callback_data": "g"}]]
        self.assertEqual(self.client.send(453, "<b>буквы</b>", keyboard, protect=True), {"message_id":12})
        req = self.opener.open.call_args.args[0]
        self.assertEqual(req.full_url, f"https://api.telegram.org/bot{TOKEN}/sendMessage")
        self.assertEqual(json.loads(req.data), {"chat_id":453,"text":"<b>буквы</b>",
                    "link_preview_options":{"is_disabled":True}, "protect_content":True,
                    "reply_markup":{"inline_keyboard":keyboard}})
        self.assertEqual(req.get_method(), "POST")
        for group in (-300, 0, True, "@public"):
            with self.assertRaises(ValueError):
                self.client.send(group, "no")
        self.assertEqual(self.opener.open.call_count, 1)

    def test_updates_allowed_and_read_timeout(self):
        self.opener.open.return_value = response({"ok":True,"result":[]})
        self.assertEqual(self.client.updates(45), [])
        req = self.opener.open.call_args.args[0]
        data = json.loads(req.data)
        self.assertEqual(data["allowed_updates"], ["message","callback_query","my_chat_member"])
        self.assertEqual(data["offset"], 45)
        self.assertLess(data["timeout"], self.opener.open.call_args.kwargs["timeout"])
        self.assertEqual(data["timeout"], LONG_POLL)

    def test_auth_retry(self):
        self.opener.open.side_effect = [
            error(429,parameters={"retry_after":29}),
            response({"ok":True, "result":{"is_bot":True,"id":1,"username":"santa_bot"}})
        ]
        wait = Mock(return_value=False)
        self.assertEqual(identify(self.client, wait)["username"], "santa_bot")
        wait.assert_called_once_with(29)

    def test_sanitized_errors(self):
        for bad in (error(401, description=TOKEN),
                    urllib.error.URLError("bad " + TOKEN), error(307, description=TOKEN),
                    response({"ok":False,"error_code":401,"description":TOKEN})):
            self.opener.open.side_effect = bad if isinstance(bad, Exception) else None
            self.opener.open.return_value = bad
            with self.assertRaises(ApiError) as raised:
                self.client.get_me()
            self.assertNotIn(TOKEN, str(raised.exception))
            self.assertNotIn("private diagnostic", str(raised.exception))

    def test_rate_limit_retries_same_send_without_domain_replay(self):
        self.opener.open.side_effect = [
            error(429,parameters={"retry_after":33}),
            response({"ok":True,"result":{"message_id":7}}),
        ]
        wait = Mock(return_value=False)
        client = TelegramClient(TOKEN,opener=self.opener,wait=wait)
        self.assertEqual(client.send(7,"Тест"), {"message_id":7})
        wait.assert_called_once_with(33)
        first, second = self.opener.open.call_args_list
        self.assertEqual(first.args[0].data, second.args[0].data)

    def test_only_active_human_admins(self):
        members = [
            {"status": status, "user":{"id":uid,"is_bot":bot}} for uid,status,bot in [
                (12,"creator",False), (13,"administrator",False), (14,"administrator",True),
                (15,"left",False), (16,"member",False), (True,"administrator",False)]
        ] + [None, {"status":"administrator"}]
        self.opener.open.return_value = response({"ok":True,"result":members})
        self.assertEqual(self.client.group_admins(-123), {12,13})
        req = self.opener.open.call_args.args[0]
        self.assertTrue(req.full_url.endswith("/getChatAdministrators"))
        self.assertEqual(json.loads(req.data), {"chat_id":-123})

    def test_match_user_on_every_group_membership_lookup(self):
        for status,flag,uid,bot,expected in [
            ("member", None, 21, False, True), ("administrator", None, 21, False, True),
            ("creator", None, 21, False, True), ("restricted", True, 21, False, True),
            ("restricted", False, 21, False, False), ("left", None, 21, False, False),
            ("kicked", None, 21, False, False), ("member", None, 22, False, False),
            ("member", None, 21, True, False), ("unknown", True, 21, False, False),
        ]:
            with self.subTest(status=status,uid=uid,flag=flag):
                row = {"status":status,"is_member":flag,"user":{"id":uid,"is_bot":bot}}
                self.opener.open.return_value = response({"ok":True,"result":row})
                self.assertIs(self.client.is_member(-99,21), expected)
                req = self.opener.open.call_args.args[0]
                self.assertTrue(req.full_url.endswith("/getChatMember"))
                self.assertEqual(json.loads(req.data),{"chat_id":-99,"user_id":21})

    def test_bot_uses_own_telegram_verified_id(self):
        self.assertFalse(self.client.is_bot_group_admin(-123))
        self.opener.open.assert_not_called()
        self.opener.open.side_effect = [
            response({"ok":True,"result":{"is_bot":True,"id":91,"username":"santa_bot"}}),
            response({"ok":True,"result":{"status":"administrator","user":{"id":91,"is_bot":True}}}),
            response({"ok":True,"result":{"status":"member","user":{"id":91,"is_bot":True}}}),
        ]
        self.client.get_me()
        self.assertTrue(self.client.is_bot_group_admin(-777))
        self.assertEqual(json.loads(self.opener.open.call_args.args[0].data),{"chat_id":-777,"user_id":91})
        self.assertFalse(self.client.is_bot_group_admin(-777))

    def test_group_lookup_errors_fail_closed(self):
        self.client.bot_id = 91
        self.opener.open.side_effect = lambda *a, **k: (_ for _ in ()).throw(error(429))
        self.assertFalse(self.client.is_bot_group_admin(-900))
        self.assertFalse(self.client.is_member(-900, 12))
        self.assertEqual(self.client.group_admins(-900),set())
        self.opener.open.reset_mock()
        self.assertFalse(self.client.is_member(900, 12))
        self.assertFalse(self.client.is_member(-900, True))
        self.assertFalse(self.client.is_bot_group_admin(False))
        self.assertEqual(self.client.group_admins("@public"),set())
        self.opener.open.assert_not_called()

    def test_outbox_never_retries_and_group_channel_is_separate(self):
        wait = Mock(return_value=False)
        client = TelegramClient(TOKEN,opener=self.opener,wait=wait)
        for group in (-2, "@group", False):
            with self.assertRaises(ValueError):
                client.send_once(group, "private")
        with self.assertRaises(ValueError):
            client.send_group(2, "public")
        self.opener.open.assert_not_called()
        self.opener.open.side_effect = error(429,parameters={"retry_after":33})
        with self.assertRaises(ApiError) as err:
            client.send_once(2, "private")
        self.assertEqual(err.exception.status,429)
        self.assertEqual(err.exception.retry_after,33)
        self.assertIs(json.loads(self.opener.open.call_args.args[0].data)["protect_content"],True)
        wait.assert_not_called()
        self.assertEqual(self.opener.open.call_count,1)
        self.opener.open.side_effect = None
        self.opener.open.return_value = response({"ok":True,"result":{"message_id":19}})
        self.assertEqual(client.send_group(-91, "public"), {"message_id":19})
        self.assertEqual(json.loads(self.opener.open.call_args.args[0].data)["chat_id"],-91)

    def test_bad_reply(self):
        self.opener.open.return_value = Reply(b"html was sent")
        with self.assertRaises(ApiError) as err:
            self.client.get_me()
        self.assertEqual(err.exception.status, 502)
        self.opener.open.return_value = response({"ok":True,"result":{"is_bot":False}})
        with self.assertRaises(ConfigurationError):
            self.client.get_me()

    def test_callback_ack_is_best_effort_and_does_not_retry(self):
        self.opener.open.side_effect = error(400, description="expired")
        self.client.answer("unique")
        self.assertEqual(json.loads(self.opener.open.call_args.args[0].data),
                         {"callback_query_id":"unique"})
        self.opener.open.side_effect = error(429)
        self.client.answer("id")
        self.assertEqual(self.opener.open.call_count, 2)

    def test_abort_auth_or_worker_conflict_without_retrying(self):
        for code in (401, 409):
            client, wait = Mock(), Mock()
            client.get_me.side_effect = ApiError(code)
            with self.assertRaises(ConfigurationError):
                identify(client, wait)
            wait.assert_not_called()


class PollTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "bot.db"
        self.cursor = Cursor(self.path, 10)
        self.addCleanup(self.cursor.close)
        self.app, self.client = Mock(), Mock()

    def run_loop(self, stop=None):
        poll(self.client,self.app,self.cursor,stopped=stop or (lambda:False),
             wait=getattr(self,"wait",lambda seconds:False))

    def test_offset_after_handle_persists_and_scoped(self):
        self.client.updates.side_effect = [
            [{"update_id":42},{"update_id":42},{"update_id":44}],
            ApiError(409)]
        with self.assertRaises(ConfigurationError):
            self.run_loop()
        self.assertEqual([x.args[0] for x in self.app.handle.call_args_list],
                         [{"update_id":42},{"update_id":44}])
        self.assertEqual([x.args[0] for x in self.client.updates.call_args_list],[None,45])
        c2 = Cursor(self.path, 10)
        c3 = Cursor(self.path, 11)
        self.addCleanup(c2.close)
        self.addCleanup(c3.close)
        self.assertEqual(c2.get(), 45)
        self.assertIsNone(c3.get())

    def test_retry_failed_send_without_ack(self):
        self.app.handle.side_effect = [ApiError(429,27), None]
        self.client.updates.side_effect = [[{"update_id":8}], [{"update_id":8}], ApiError(409)]
        self.wait = Mock(return_value=False)
        with self.assertRaises(ConfigurationError):
            self.run_loop()
        self.wait.assert_called_once_with(27)
        self.assertEqual([x.args[0] for x in self.client.updates.call_args_list],[None,None,9])

    def test_closed_chat_not_poison_queue(self):
        self.app.handle.side_effect = [ApiError(403), None]
        self.client.updates.side_effect = [[{"update_id":8},{"update_id":9}], ApiError(409)]
        with self.assertRaises(ConfigurationError):
            self.run_loop()
        self.assertEqual(self.cursor.get(),10)

    def test_unexpected_error_is_not_acknowledged(self):
        self.app.handle.side_effect = RuntimeError("fail")
        self.client.updates.return_value = [{"update_id":8}]
        with self.assertRaises(RuntimeError):
            self.run_loop()
        self.assertIsNone(self.cursor.get())

    def test_old_offset_expires(self):
        with patch("santa_bot.telegram.time.time", return_value=0):
            self.cursor.set(823)
        self.assertIsNone(self.cursor.get())

    def test_backoff_stoppable(self):
        self.client.updates.side_effect = [ApiError(502),ApiError(),ApiError(429,37)]
        self.wait = Mock(side_effect=[False,False,True])
        self.run_loop()
        self.assertEqual([x.args[0] for x in self.wait.call_args_list],[1,2,37])

    def test_scheduler_catch_up_and_shutdown(self):
        store, app, stop, failed = Mock(), Mock(), threading.Event(), threading.Event()
        app.tick.side_effect = lambda: stop.set()
        clock_worker(lambda:store,lambda db:app,stop,failed,interval=0)
        app.tick.assert_called_once()
        store.close.assert_called_once()
        self.assertFalse(failed.is_set())


class RunnerIntegrationTests(unittest.TestCase):
    def test_bound_database_accepts_same_identity_and_rejects_another_startup(self):
        from contextlib import redirect_stderr
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "santa.db"
            bind_database_identity(path, 421)
            bind_database_identity(path, 421)  # includes renewing this same bot's token
            fake = Mock()
            fake.get_me.return_value = {"id": 515, "username": "second_test_bot"}
            with (patch.dict(os.environ, {"BOT_TOKEN": TOKEN, "SANTA_DB": str(path)}),
                  patch("santa_bot.__main__.signal.signal"),
                  patch("santa_bot.__main__.os.umask"),
                  patch("santa_bot.__main__.TelegramClient", return_value=fake),
                  patch("santa_bot.__main__.clock_worker") as worker,
                  redirect_stderr(io.StringIO()) as errors):
                self.assertEqual(main(), 2)
            self.assertIn("другому боту", errors.getvalue())
            self.assertNotIn(TOKEN, errors.getvalue())
            worker.assert_not_called()
            fake.updates.assert_not_called()

    def test_legacy_migration_requires_one_matching_id_or_empty_database(self):
        from santa_bot.store import Store
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "santa.db"
            legacy = Store(path)
            legacy.create_game(101, "Саша", "Друзья")
            legacy.close()
            with self.assertRaises(ConfigurationError):
                bind_database_identity(path, 421)
            cursor = Cursor(path, 421)
            cursor.set(15)
            cursor.close()
            with self.assertRaises(ConfigurationError):
                bind_database_identity(path, 515)
            bind_database_identity(path, 421)
            current = Store(path)
            self.assertEqual(current.list_games(101)[0].title, "Друзья")
            current.close()

    def test_process_guard_is_released_without_removing_sidecar(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "santa.db"
            code = ("from pathlib import Path\n"
                    "import sys\n"
                    "from santa_bot.__main__ import single_worker_guard, ConfigurationError\n"
                    "try:\n with single_worker_guard(Path(sys.argv[1])): pass\n"
                    "except ConfigurationError: raise SystemExit(2)\n")
            probe = [sys.executable, "-c", code, str(path)]
            with single_worker_guard(path):
                self.assertEqual(subprocess.run(probe, timeout=5).returncode, 2)
            self.assertEqual(subprocess.run(probe, timeout=5).returncode, 0)
            self.assertTrue(path.with_name(path.name + ".worker-lock").is_file())

    def test_idle_process_catches_up_due_game_without_a_real_bot(self):
        from santa_bot.store import Store
        from santa_bot.app import BotApp

        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "santa.db"
            # Simulate the durable cursor of a populated v0.6.1 installation.
            legacy_cursor = Cursor(path, 421)
            legacy_cursor.set(12)
            legacy_cursor.close()
            store = Store(path)
            self.addCleanup(store.close)
            game = store.create_game(1, "Первый", "Праздник")
            store.join_game(game.invite_token, 2, "Второй")
            store.join_game(game.invite_token, 3, "Третий")
            with patch("santa_bot.store.time.time", return_value=10):
                store.set_draw_at(game.id, 1, 200)
            ran, flushed = threading.Event(), threading.Event()
            tick = BotApp.tick

            def observe_tick(app):
                tick(app)
                ran.set()

            def fake_updates(offset):
                # Simulate the long poll having no user traffic, then Ctrl+C.
                self.assertTrue(ran.wait(5))
                self.assertTrue(flushed.wait(5))
                raise KeyboardInterrupt

            fake = Mock()
            fake.get_me.return_value = {"id": 421, "username":"demo_test_bot"}
            fake.updates.side_effect = fake_updates
            with (patch.dict(os.environ, {"BOT_TOKEN":TOKEN,"SANTA_DB":str(path)}),
                  patch("santa_bot.__main__.signal.signal"),
                  patch("santa_bot.__main__.os.umask"),
                  patch("santa_bot.__main__.TelegramClient",return_value=fake),
                  patch.object(BotApp, "tick", observe_tick),
                  patch.object(BotApp, "flush_deliveries", lambda app: flushed.set(), create=True)):
                self.assertEqual(main(), 0)
            fake.get_me.assert_called_once()
            fake.send.assert_not_called()
            self.assertEqual(store.get_game(game.id, 1).state, "drawn")


if __name__ == "__main__":
    unittest.main()
