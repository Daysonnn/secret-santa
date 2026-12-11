"""Decode the actual multipart body without using the Telegram API or external files."""
import base64
import io
import json
import tempfile
import unittest
from email import policy
from email.parser import BytesParser
from pathlib import Path
from unittest.mock import Mock, patch

from santa_bot.telegram import ApiError, TelegramClient

# A real 3x3 JPEG fixture, generated from one solid colour; no image library needed.
PHOTO = base64.b64decode(
    "/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAAgGBgcGBQgHBwcJCQgKDBQNDAsLDBkSEw8UHRofHh0aHBwg"
    "JC4nICIsIxwcKDcpLDAxNDQ0Hyc5PTgyPC4zNDL/2wBDAQkJCQwLDBgNDRgyIRwhMjIyMjIyMjIyMjIy"
    "MjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjL/wAARCAADAAMDASIA"
    "AhEBAxEB/8QAFQABAQAAAAAAAAAAAAAAAAAAAAT/xAAUEAEAAAAAAAAAAAAAAAAAAAAA/8QAFQEBAQAAAAAAAAAA"
    "AAAAAAAABAX/xAAUEQEAAAAAAAAAAAAAAAAAAAAA/9oADAMBAAIRAxEAPwCIBSKf/9k=")


class Response(io.BytesIO):
    def __init__(self, status=200, why=""):
        self.status = status
        doc = {"ok": True, "result": {"message_id": 29}} if status == 200 else {
            "ok": False, "error_code": status, "description": why}
        super().__init__(json.dumps(doc).encode())

    def getcode(self):
        return self.status


class RichPhotoTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.art = root / "art"
        self.art.mkdir()
        self.image = self.art / "invite.jpg"
        self.image.write_bytes(PHOTO)
        self.enterContext(patch("santa_bot.telegram.ASSET_DIR", self.art))
        self.opener, self.wait = Mock(), Mock(return_value=False)
        self.client = TelegramClient("123:" + "x" * 24, opener=self.opener, wait=self.wait)
        self.keyboard = [[{"text": "Играть", "callback_data": "g:1", "style": "primary"}]]
        self.html = "<h2>Почта</h2><p>Имя &amp; ещё</p>"
        self.text = "Почта\nИмя & ещё"

    def send(self, group=False):
        return self.client.send_rich(-123 if group else 12, self.text, self.html, self.keyboard,
                                     photo=self.image, protect=not group, once=not group)

    def test_wire_media_multipart_and_json_fields_use_matching_ids(self):
        for group in (False, True):
            with self.subTest(group=group):
                self.opener.reset_mock()
                self.opener.open.return_value = Response()
                self.assertEqual(self.send(group), {"message_id": 29})
                self.opener.open.assert_called_once()
                req = self.opener.open.call_args.args[0]
                self.assertTrue(req.full_url.endswith("/sendRichMessage"))
                header = req.get_header("Content-type")
                mime = BytesParser(policy=policy.default).parsebytes(
                    f"Content-Type: {header}\r\n\r\n".encode() + req.data)
                self.assertTrue(mime.is_multipart())
                self.assertEqual(mime.defects, [])
                self.assertTrue(req.data.endswith(("--" + mime.get_boundary() + "--\r\n").encode()))
                parts = {p.get_param("name", header="content-disposition"): p for p in mime.iter_parts()}
                def field(key):
                    return parts[key].get_payload(decode=True).decode("utf-8")
                rich = json.loads(field("rich_message"))
                self.assertTrue(rich["html"].startswith('<img src="tg://photo?id=board"/>\n'))
                self.assertTrue(rich["html"].endswith(self.html))
                self.assertIs(rich["skip_entity_detection"], True)
                self.assertEqual(rich["media"], [{"id": "board", "media": {"type": "photo",
                                                                          "media": "attach://board_file"}}])
                photo = parts["board_file"]
                self.assertEqual(photo.get_content_type(), "image/jpeg")
                self.assertEqual(photo.get_filename(), "board.jpg")
                self.assertEqual(photo.get_payload(decode=True), PHOTO)
                self.assertNotIn(str(self.art).encode(), req.data)
                self.assertEqual(json.loads(field("reply_markup")), {"inline_keyboard": self.keyboard})
                self.assertEqual(field("chat_id"), "-123" if group else "12")
                if group:
                    self.assertNotIn("protect_content", parts)
                else:
                    self.assertEqual(field("protect_content"), "true")
                self.assertNotIn("text", parts)

    def test_bundled_artwork_is_reused_and_refreshed_after_replacement(self):
        from santa_bot.telegram import _board_photo, _read_board
        _read_board.cache_clear()
        self.addCleanup(_read_board.cache_clear)
        first = _board_photo(self.image)
        self.assertIsNotNone(first)
        self.assertIs(_board_photo(self.image), first)
        self.assertEqual((_read_board.cache_info().misses, _read_board.cache_info().hits), (1, 1))
        replacement = self.image.with_suffix(".update")
        replacement.write_bytes(PHOTO)
        replacement.replace(self.image)
        second = _board_photo(self.image)
        self.assertEqual(second, first)
        self.assertEqual(_read_board.cache_info().misses, 2)

    def test_definitive_media_only_rejection_resends_standalone_rich_card(self):
        for code, reason in [(400, "Bad Request: PHOTO_INVALID_DIMENSIONS"),
                             (403, "Forbidden: CHAT_SEND_PHOTOS_FORBIDDEN")]:
            with self.subTest(code=code, reason=reason):
                self.opener.reset_mock()
                self.opener.open.side_effect = [Response(code, reason), Response()]
                self.send()
                first, second = [c.args[0] for c in self.opener.open.call_args_list]
                self.assertEqual(first.full_url, second.full_url)
                self.assertEqual(second.get_header("Content-type"), "application/json")
                payload = json.loads(second.data)
                self.assertEqual(payload["rich_message"], {"html": self.html, "skip_entity_detection": True})
                self.assertEqual(payload["chat_id"], 12)
                self.assertIs(payload["protect_content"], True)
                self.assertEqual(payload["reply_markup"], {"inline_keyboard": self.keyboard})
        self.wait.assert_not_called()

    def test_unknown_method_skips_further_rich_calls(self):
        self.opener.open.side_effect = [Response(404, "Not Found"), Response()]
        self.send()
        first, second = [c.args[0] for c in self.opener.open.call_args_list]
        self.assertTrue(first.full_url.endswith("/sendRichMessage"))
        self.assertTrue(second.full_url.endswith("/sendPhoto"))
        header = second.get_header("Content-type")
        mime = BytesParser(policy=policy.default).parsebytes(
            f"Content-Type: {header}\r\n\r\n".encode() + second.data)
        parts = {p.get_param("name", header="content-disposition"): p.get_payload(decode=True)
                 for p in mime.iter_parts()}
        self.assertEqual(parts["protect_content"], b"true")
        self.assertEqual(parts["chat_id"], b"12")
        self.assertEqual(json.loads(parts["reply_markup"]), {"inline_keyboard": self.keyboard})
        self.assertIn("Имя &amp; ещё".encode(), parts["caption"])
        self.assertEqual(parts["photo"], PHOTO)

    def test_ambiguous_network_and_unrelated_403_never_downgrade(self):
        for first in (TimeoutError(), Response(502, "PHOTO_INVALID_DIMENSIONS"),
                      Response(403, "Forbidden: bot was blocked by the user"),
                      Response(400, "Bad Request: chat not found")):
            self.opener.reset_mock()
            self.opener.open.side_effect = [first]
            with self.assertRaises(ApiError):
                self.send()
            self.opener.open.assert_called_once()
        self.wait.assert_not_called()

    def test_allowlist_and_symlink_escape_checked_before_network(self):
        for path in (self.art.parent / "data.jpg", self.art / "unknown.jpg", "https://example.test/"):
            with self.assertRaises(ValueError):
                self.client.send_rich(9, self.text, self.html, photo=path)
        outside = self.art.parent / "secret.jpg"
        outside.write_bytes(PHOTO)
        link = self.art / "letter.jpg"
        link.symlink_to(outside)
        with self.assertRaises(ValueError):
            self.client.send_rich(9, self.text, self.html, photo=link)
        self.opener.open.assert_not_called()

    def test_missing_invalid_or_large_asset_gracefully_sends_without_image(self):
        for content in [None, b"not an image", PHOTO]:
            with self.subTest(content_size=len(content or b"")):
                self.opener.reset_mock()
                self.image.unlink(missing_ok=True)
                if content is not None:
                    self.image.write_bytes(content)
                self.opener.open.return_value = Response()
                with patch("santa_bot.telegram.MAX_BOARD_BYTES", 22):
                    self.send()
                self.opener.open.assert_called_once()
                req = self.opener.open.call_args.args[0]
                self.assertEqual(json.loads(req.data)["rich_message"]["html"], self.html)
                self.assertNotIn("media", json.loads(req.data)["rich_message"])
