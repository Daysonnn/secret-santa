"""Verify Telegram menu payload and non-blocking startup without live traffic."""
import json
import os
import threading
import unittest
from contextlib import nullcontext
from unittest.mock import Mock, patch

from santa_bot.__main__ import main
from santa_bot.telegram import TelegramClient
from test_telegram import TOKEN, error, response


class CommandMenuTest(unittest.TestCase):
    def test_only_registers_private_commands_and_native_input_button(self):
        opener = Mock()
        opener.open.side_effect = [response({"ok": True, "result": True}) for _ in range(2)]
        TelegramClient(TOKEN, opener=opener).register_private_menu(lambda: False)
        first, second = [call.args[0] for call in opener.open.call_args_list]
        self.assertTrue(first.full_url.endswith("/setMyCommands"))
        self.assertTrue(second.full_url.endswith("/setChatMenuButton"))
        commands = json.loads(first.data)
        self.assertEqual(commands["scope"], {"type": "all_private_chats"})
        self.assertEqual({item["command"] for item in commands["commands"]},
                         {"start", "games", "mygift", "new", "cancel", "privacy"})
        self.assertEqual(json.loads(second.data), {"menu_button": {"type": "commands"}})

    def test_failed_registration_does_not_replace_menu_or_back_off(self):
        opener = Mock()
        opener.open.side_effect = error(429, parameters={"retry_after": 15})
        wait = Mock()
        client = TelegramClient(TOKEN, opener=opener, wait=wait)
        with self.assertLogs("santa_bot.telegram", level="WARNING") as logs:
            client.register_private_menu(lambda: False)
        opener.open.assert_called_once()
        wait.assert_not_called()
        self.assertNotIn(TOKEN, str(logs.output))

    def test_poll_starts_while_menu_registration_is_blocked(self):
        fake = Mock()
        fake.get_me.return_value = {"id": 421, "username": "demo_test_bot"}
        started, release, finished = threading.Event(), threading.Event(), threading.Event()

        def register(stopped):
            started.set()
            try:
                release.wait(5)
            finally:
                finished.set()

        def updates(_offset):
            self.assertTrue(started.wait(2))
            self.assertFalse(finished.is_set())
            release.set()
            raise KeyboardInterrupt

        fake.register_private_menu.side_effect = register
        fake.updates.side_effect = updates
        with (patch.dict(os.environ, {"BOT_TOKEN": TOKEN, "SANTA_DB": "data/santa.db"}),
              patch("santa_bot.__main__.Path.mkdir"),
              patch("santa_bot.__main__.signal.signal"),
              patch("santa_bot.__main__.os.umask"),
              patch("santa_bot.__main__.clock_worker"),
              patch("santa_bot.__main__.Cursor"),
              patch("santa_bot.__main__.bind_database_identity"),
              patch("santa_bot.__main__.single_worker_guard", return_value=nullcontext()),
              patch("santa_bot.store.Store"),
              patch("santa_bot.__main__.TelegramClient", return_value=fake)):
            self.assertEqual(main(), 0)
        self.assertTrue(finished.wait(2))
        fake.register_private_menu.assert_called_once()
