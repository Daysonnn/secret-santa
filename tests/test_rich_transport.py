"""Black-box HTTP payload tests; no credentials, Telegram IDs or network required."""
import io
import json
import unittest
from unittest.mock import Mock

from santa_bot.telegram import ApiError, TelegramClient


class Response(io.BytesIO):
    def __init__(self, status, value):
        super().__init__(json.dumps(value).encode())
        self.status = status

    def getcode(self):
        return self.status


def success():
    return Response(200, {"ok": True, "result": {"message_id": 7}})


def rejected(status, message):
    return Response(status, {"ok": False, "error_code": status, "description": message})


class RichTransportTests(unittest.TestCase):
    def setUp(self):
        self.opener = Mock()
        self.wait = Mock(return_value=False)
        self.client = TelegramClient("123:" + "x" * 24, opener=self.opener, wait=self.wait)
        self.text = "Привет\nА <Б> & Г"
        self.html = "<h2>Привет</h2><p>А &lt;Б&gt; &amp; Г</p>"
        self.keyboard = [[{"text": "Открыть", "callback_data": "g:1", "style": "primary"}],
                         [{"text": "Код", "copy_text": {"text": "DEMO"}}]]

    def requests(self):
        return [(c.args[0].full_url.rsplit("/", 1)[-1], json.loads(c.args[0].data))
                for c in self.opener.open.call_args_list]

    def test_native_group_and_protected_private_with_keyboard(self):
        for chat_id, protect in [(-12, False), (14, True)]:
            with self.subTest(chat_id=chat_id):
                self.opener.reset_mock()
                self.opener.open.return_value = success()
                self.assertEqual(self.client.send_rich(chat_id, self.text, self.html, self.keyboard,
                                                       protect=protect, once=protect), {"message_id": 7})
                [(method, payload)] = self.requests()
                self.assertEqual(method, "sendRichMessage")
                self.assertEqual(payload["rich_message"], {"html": self.html, "skip_entity_detection": True})
                self.assertEqual(payload["reply_markup"], {"inline_keyboard": self.keyboard})
                self.assertEqual(payload["chat_id"], chat_id)
                self.assertIs(payload.get("protect_content", False), protect)
                self.assertNotIn("text", payload)
                self.assertNotIn("parse_mode", payload)

    def test_only_confirmed_missing_method_or_format_errors_send_escaped_fallback(self):
        for failure in [rejected(404, "Not Found"), rejected(400, "Bad Request: can't parse rich message"),
                        rejected(400, "Bad Request: unsupported start tag bad-tag")]:
            with self.subTest(failure=failure.status):
                self.opener.reset_mock()
                self.opener.open.side_effect = [failure, success()]
                self.client.send_rich(9, self.text, self.html, self.keyboard, protect=True, once=True)
                first, fallback = self.requests()
                self.assertEqual([first[0], fallback[0]], ["sendRichMessage", "sendMessage"])
                self.assertEqual(fallback[1], {"chat_id": 9, "protect_content": True,
                                              "reply_markup": {"inline_keyboard": self.keyboard},
                                              "text": "Привет\nА &lt;Б&gt; &amp; Г", "parse_mode": "HTML",
                                              "link_preview_options": {"is_disabled": True}})
        self.wait.assert_not_called()

    def test_no_format_retry_on_uncertain_send_permission_or_untrusted_proxy(self):
        for fault in [OSError("private"), rejected(403, "Forbidden"),
                      rejected(500, "Bad Request: can't parse rich message"), rejected(400, "chat not found"),
                      rejected(404, "wrong account"), rejected(400, "can't send rich messages to this chat"),
                      Response(404, {"description": "Not Found"}), Response(200, {"broken": True})]:
            with self.subTest(fault=type(fault)):
                self.opener.reset_mock()
                self.opener.open.side_effect = [fault]
                with self.assertRaises(ApiError):
                    self.client.send_rich(9, self.text, self.html)
                self.assertEqual(len(self.requests()), 1)
        self.wait.assert_not_called()

    def test_ambiguous_fallback_failure_is_not_retried(self):
        self.opener.open.side_effect = [rejected(404, "Not Found"), TimeoutError()]
        with self.assertRaises(ApiError):
            self.client.send_rich(7, self.text, self.html)
        self.assertEqual([m for m, _ in self.requests()], ["sendRichMessage", "sendMessage"])
        self.wait.assert_not_called()

    def test_strict_chat_and_message_ids_no_private_card_in_group(self):
        for bad in (False, True, 0, "test", 2**52, -(2**52), -1.0):
            with self.assertRaises(ValueError):
                self.client.send_rich(bad, self.text, self.html)
        for opts in ({"protect": True}, {"once": True}, {"protect": True, "once": True}):
            with self.assertRaises(ValueError):
                self.client.send_rich(-123, self.text, self.html, **opts)
        for mid in (False, True, -1, 0, "3", None):
            with self.assertRaises(ValueError):
                self.client.edit_rich(123, mid, self.text, self.html)
        self.opener.open.assert_not_called()

    def test_edits_in_place_on_native_and_legacy_no_duplicate_on_noop(self):
        self.opener.open.side_effect = [
            rejected(400, "Bad Request: message text is empty"),
            rejected(400, "Bad Request: message is not modified: contents exactly the same"),
        ]
        self.assertEqual(self.client.edit_rich(1, 9, self.text, self.html, self.keyboard), {"message_id": 9})
        first, fallback = self.requests()
        self.assertEqual(first[0], "editMessageText")
        self.assertEqual(fallback[0], "editMessageText")
        self.assertEqual(first[1]["message_id"], 9)
        self.assertEqual(fallback[1]["message_id"], 9)
        self.assertEqual(first[1]["reply_markup"], fallback[1]["reply_markup"])
        self.assertIn("rich_message", first[1])
        self.assertNotIn("text", first[1])
        self.assertNotIn("rich_message", fallback[1])
        self.assertNotIn("protect_content", first[1])
        self.assertEqual(fallback[1]["parse_mode"], "HTML")

    def test_edit_lost_response_or_deleted_message_does_not_send_new(self):
        for fault, reason in [(TimeoutError(), ""), (rejected(400, "Bad Request: message to edit not found"),
                                                     "not_editable")]:
            self.opener.reset_mock()
            self.opener.open.side_effect = [fault]
            with self.assertRaises(ApiError) as err:
                self.client.edit_rich(1, 7, self.text, self.html)
            self.assertEqual(err.exception.reason, reason)
            self.assertEqual([m for m, _ in self.requests()], ["editMessageText"])

    def test_outbox_rate_limit_single_attempt(self):
        self.opener.open.side_effect = [
            Response(429, {"ok": False, "error_code": 429, "description": "Too Many Requests",
                           "parameters": {"retry_after": 15}})]
        with self.assertRaises(ApiError) as err:
            self.client.send_rich(9, self.text, self.html, protect=True, once=True)
        self.assertEqual(err.exception.retry_after, 15)
        self.wait.assert_not_called()
        self.assertEqual(len(self.requests()), 1)
