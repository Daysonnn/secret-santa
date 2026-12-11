"""Offline demo through the real BotApp, with fictional users and no Telegram traffic."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import sys

# Allow invocation from repository root without installing the project.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from santa_bot.app import BotApp
from santa_bot.cards import with_art
from santa_bot.store import Store


class LocalTransport:
    def __init__(self, *, admins=(101,), members=(101, 102, 103, 104)):
        self.sent = []
        self.answers = []
        self.admins = set(admins)
        self.members = set(members)

    def group_admins(self, group_id):
        return self.admins

    def is_bot_group_admin(self, group_id):
        return True

    def is_member(self, group_id, user_id):
        return user_id in self.members

    def send_group(self, chat_id, text, keyboard=None):
        return self.send(chat_id, text, keyboard)

    def send_once(self, chat_id, text, keyboard=None, *, protect=True):
        return self.send(chat_id, text, keyboard, protect=protect)

    def send(self, chat_id, text, keyboard=None, *, protect=False):
        self.sent.append({"to": chat_id, "text": text, "keyboard": keyboard or [], "protected": protect})
        return {"message_id": len(self.sent)}

    def send_rich(self, chat_id, text, html, keyboard=None, *, protect=False, once=False, photo=None, short_caption=None, short_keyboard=None):
        if chat_id < 0:
            result = self.send_group(chat_id, text, keyboard)
        elif once:
            result = self.send_once(chat_id, text, keyboard, protect=protect)
        else:
            result = self.send(chat_id, text, keyboard, protect=protect)
        self.sent[-1]["rich_html"] = with_art(html, photo.stem) if photo else html
        if photo is not None:
            self.sent[-1]["photo"] = photo.stem
        return result

    def send_ephemeral_group_setup(self, chat_id, callback_id, text, keyboard):
        return self.send(chat_id, text, keyboard)

    def update_group_card(self, chat_id, message_id, kind, text, html, keyboard, photo):
        item = self.sent[message_id - 1]
        assert item["to"] == chat_id
        item.update(text=text, keyboard=keyboard, rich_html=with_art(html, photo.stem) if photo else html)

    def answer(self, callback_id, text=None):
        self.answers.append((callback_id, text))


class Conversation:
    def __init__(self, app):
        self.app = app
        self.n = 100

    def send(self, uid, name, text, *, group=False):
        self.n += 1
        self.app.handle({"update_id": self.n, "message": {
            "message_id": self.n, "from": {"id": uid, "first_name": name},
            "chat": {"id": -123 if group else uid, "type": "group" if group else "private",
                     "title": "Новый год дома" if group else None},
            "text": text,
        }})

    def press(self, uid, name, data, *, group=False):
        self.n += 1
        self.app.handle({"update_id": self.n, "callback_query": {
            "id": str(self.n), "from": {"id": uid, "first_name": name},
            "data": data, "message": {"chat": {
                "id": -123 if group else uid, "type": "group" if group else "private"
            }},
        }})


def run():
    with tempfile.TemporaryDirectory() as tmp:
        store = Store(Path(tmp) / "demo.sqlite")
        io = LocalTransport()
        import time
        clock = int(time.time())
        app = BotApp(store, io, "LocalSantaDemoBot", clock=lambda: clock + ui.n * 2)
        ui = Conversation(app)
        app.handle({"my_chat_member": {"chat": {"id": -123, "type": "group"},
                                       "old_chat_member": {"status": "left"},
                                       "new_chat_member": {"status": "member"}}})
        welcome = {"slug": "welcome", **io.sent[-1]}
        ui.press(101, "Саша", "group_setup", group=True)
        setup_hint = {"slug": "setup-hint", **io.sent[-1]}
        game = store.list_games(101)[0]
        ui.send(101, "Саша", f"/start setup_{game.id}")
        ui.press(101, "Саша", f"budget:{game.id}")
        ui.send(101, "Саша", "1500–2000 ₽")
        ui.press(101, "Саша", f"handoff:{game.id}")
        ui.send(101, "Саша", "31.12.2026")
        draft = {"slug": "draft", **io.sent[-1]}
        ui.press(101, "Саша", f"publish:{game.id}")
        published_post = next(m for m in io.sent if m["to"] == -123 and
                               any("?start=g_" in b.get("url", "") for r in m["keyboard"] for b in r))
        wish = ["Кофе в зёрнах", "Альбом для рисунков", "Хороший чай", "Книга или термокружка"]
        avoid = ["Сладости с орехами", "Косметику", "Ароматические свечи", "Одежду"]
        people = [(101, "Саша"), (102, "Лера"), (103, "Максим"), (104, "Соня")]
        for (uid, name), idea, no in zip(people, wish, avoid):
            ui.send(uid, name, "/start g_" + game.invite_token)
            ui.press(uid, name, "j:" + game.invite_token)
            ui.press(uid, name, f"wish_edit:{game.id}")
            ui.send(uid, name, idea)
            ui.press(uid, name, f"avoid_edit:{game.id}")
            ui.send(uid, name, no)
        app.sync_cards()
        announcement = {"slug": "group", "action": "Опубликовать приглашение", **published_post}
        ui.press(101, "Саша", f"exSet:{game.id}:101:102")
        ui.press(101, "Саша", f"g:{game.id}")
        organizer = {"slug": "organizer", "action": "Мои игры", **io.sent[-1]}
        ui.press(102, "Лера", f"wish:{game.id}")
        wishes = {"slug": "wishes", "action": "Мои пожелания", **io.sent[-1]}
        ui.press(101, "Саша", f"confirm:{game.id}")
        draw = io.sent[-1]["keyboard"][0][0]["callback_data"]
        ui.press(101, "Саша", draw)
        app.flush_deliveries()
        app.flush_deliveries()
        private_messages = [m for m in io.sent if m["protected"] and "Кому ты даришь:" in m["text"]]
        assert len(private_messages) == 4 and len({m["to"] for m in private_messages}) == 4
        recipient = {"slug": "recipient", **next(m for m in private_messages if m["to"] == 102)}
        assert "4 участника" in organizer["text"]
        assert "1500–2000 ₽" in organizer["text"] and "31.12.2026" in recipient["text"]
        assert "Что хочет получить" in recipient["text"] and "Что не хочет получить" in recipient["text"]
        assert "Кому ты даришь: Саша" not in recipient["text"]
        if "--message-styles" in sys.argv:
            ui.send(101, "Саша", "/new")
            create = {"slug": "create", **io.sent[-1]}
            other = store.create_game(111, "Маша", "Друзья")
            ui.press(111, "Маша", f"wish_edit:{other.id}")
            wish_entry = {"slug": "wish-entry", **io.sent[-1]}
            ui.press(111, "Маша", f"schedule:{other.id}")
            draw_time = {"slug": "draw-time", **io.sent[-1]}
        # The URL is only shown as a keyboard label in the renderer; discard all
        # wire data from the published fixture independently of that renderer.
        store.close()
        screens = [announcement, organizer, recipient]
        if "--all-screens" in sys.argv or "--message-styles" in sys.argv:
            screens.insert(2, wishes)
        if "--message-styles" in sys.argv:
            screens.extend((welcome, setup_hint, draft, create, wish_entry, draw_time))
        for screen in screens:
            screen.pop("to", None)
            screen.pop("protected", None)
            screen["keyboard"] = [[{k: b[k] for k in ("text", "style") if k in b}
                                   for b in row] for row in screen["keyboard"]]
        return screens


if __name__ == "__main__":
    print(json.dumps(run(), ensure_ascii=False, indent=2))
