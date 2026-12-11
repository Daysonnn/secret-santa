import json
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from santa_bot.telegram import TelegramClient, _PersistentHttps
from test_telegram import TOKEN, response
from tools.demo import LocalTransport, Conversation
from santa_bot.app import BotApp
from santa_bot.store import Store


class LatencyTests(unittest.TestCase):
    def test_slow_callback_ack_does_not_hold_reply(self):
        entered, release, stop = threading.Event(), threading.Event(), threading.Event()

        def mock_open(req, **kwargs):
            if req.selector.endswith("/answerCallbackQuery"):
                entered.set()
                if not release.wait(5):
                    raise AssertionError("slow ACK shouldn't hold action")
                return response({"ok": True, "result": True})
            self.assertTrue(req.selector.endswith("/sendMessage"))
            return response({"ok": True, "result": {"message_id": 8}})

        client = TelegramClient(TOKEN, opener=Mock(open=mock_open))
        worker = client.start_callback_worker(stop)
        try:
            client.answer("opaque-fixture")
            self.assertTrue(entered.wait(2))
            self.assertEqual(client.send(7, "Тест"), {"message_id": 8})
            self.assertFalse(release.is_set())
        finally:
            release.set()
            stop.set()
            worker.join(2)

    def test_art_upload_is_reused_and_no_message_content_enters_cache(self):
        opener = Mock()
        art = Path(__file__).resolve().parents[1] / "santa_bot/art/invite.jpg"
        opener.open.side_effect = [
            response({"ok": True, "result": {"rich_message": {"blocks": [
                {"type": "photo", "photo": [{"file_id": "TG_fixture"}]}
            ]}}}),
            response({"ok": True, "result": {}}),
        ]
        client = TelegramClient(TOKEN, opener=opener)
        client.send_rich(7, "Первый текст", "<h3>Один</h3>", photo=art)
        client.send_rich(8, "Второй текст", "<h3>Два</h3>", photo=art)
        first, second = [c.args[0] for c in opener.open.call_args_list]
        self.assertIn(b"multipart/form-data", first.get_header("Content-type").encode())
        data = json.loads(second.data)
        self.assertEqual(data["rich_message"]["media"][0]["media"]["media"], "TG_fixture")
        self.assertEqual(data["chat_id"], 8)
        self.assertNotIn("Один", data["rich_message"]["html"])

    def test_shared_direct_transport_reuses_connection_and_sets_per_call_timeout(self):
        with patch("santa_bot.telegram.http.client.HTTPSConnection") as ctor:
            conn = ctor.return_value
            conn.getresponse.side_effect = [Mock(status=200, read=lambda _: b"{}"), Mock(status=200, read=lambda _: b"{}")]
            wire = _PersistentHttps()
            wire.request("/fixture", b"{}", "application/json", 8)
            wire.request("/fixture", b"{}", "application/json", 2)
            ctor.assert_called_once()
            self.assertEqual(conn.request.call_count, 2)
            conn.sock.settimeout.assert_called_with(2)

    def test_throttled_private_messages_explain_wait_once(self):
        store = Store(":memory:")
        io = LocalTransport()
        app = BotApp(store, io, "LocalSantaDemoBot", clock=lambda: 1_800_000_000)
        ui = Conversation(app)
        for _ in range(19):
            ui.send(101, "Саша", "текст")
        self.assertEqual(len([m for m in io.sent if "Слишком много сообщений" in m["text"]]), 1)
        store.close()
