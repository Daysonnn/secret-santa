import tempfile
import unittest
from pathlib import Path

from santa_bot.app import BotApp
from santa_bot.store import Store, StoreError
from santa_bot.telegram import ApiError
from tools.demo import LocalTransport, Conversation


class GroupTransport(LocalTransport):
    def __init__(self):
        super().__init__()
        self.edits = []
        self.owner_edits = []
        self.fail = False

    def send_rich(self, cid, *args, **kwargs):
        result = super().send_rich(cid, *args, **kwargs)
        return result | ({"rich_message": {"blocks": [{"type": "photo"}]}} if kwargs.get("photo") else {})

    def update_owner_card(self, chat, mid, kind, text, html, keys, photo):
        self.owner_edits.append((chat, mid, kind, text, html))

    def update_group_card(self, chat, mid, kind, text, html, keys, photo):
        if self.fail:
            raise ApiError(429, 30)
        self.edits.append((chat, mid, kind, text, html, keys, photo))


class RosterTests(unittest.TestCase):
    def test_group_count_edits_same_post_and_retries_after_restart_without_leaking_names(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'db.sqlite'
            store = Store(path)
            io = GroupTransport()
            now = [1_800_000_000]
            app = BotApp(store, io, 'LocalSantaDemoBot', clock=lambda: now[0])
            game = store.create_group_game(-123, 101, 'Саша', 'Новый год', draft=True)
            ui = Conversation(app)
            ui.press(101, "Саша", f"publish:{game.id}")
            public = next(m for m in io.sent if m['to'] < 0)
            self.assertIn('Участников: 1', public['text'])
            self.assertIn('invite', public.get('photo', ''))
            app.game(101, game.id)
            io.fail = True
            ui.press(102, "Имя Гостя", f"j:{game.invite_token}")
            self.assertFalse(io.edits)
            self.assertFalse(io.owner_edits)
            app.sync_cards()
            self.assertEqual(len(io.owner_edits), 1)
            self.assertEqual(io.owner_edits[0][:3], (101, 3, 'rich'))
            self.assertIn('Имя Гостя', io.owner_edits[0][4])
            store.close()
            store = Store(path)
            app = BotApp(store, io, 'LocalSantaDemoBot', clock=lambda: now[0])
            now[0] += 31
            io.fail = False
            app.sync_cards()
            self.assertEqual(len(io.edits), 1)
            self.assertEqual(io.edits[0][:3], (-123, 1, 'rich'))
            self.assertIn('Участников: 2', io.edits[0][3])
            self.assertNotIn('Имя Гостя', io.edits[0][3])
            app.game(101, game.id)
            self.assertIn('<details><summary>Участники · 2', io.sent[-1]['rich_html'])
            self.assertIn('Имя Гостя', io.sent[-1]['rich_html'])
            self.assertFalse(any(b['text'] == 'Участники' for row in io.sent[-1]['keyboard'] for b in row))
            self.assertEqual(sum(m['to'] < 0 for m in io.sent), 1)
            store.leave_game(game.id, 102)
            app.sync_cards()
            self.assertTrue('Участников: 1' in io.edits[-1][3])
            app.sync_cards()
            self.assertEqual(len(io.edits), 2)
            store.close()

    def test_only_unopened_group_setup_expires(self):
        store = Store(":memory:")
        t = 1_800_000_000
        abandoned = store.create_group_game(-101, 101, "Саша", "Друзья", draft=True, setup_now=t)
        with self.assertRaisesRegex(StoreError, "group_busy"):
            store.create_group_game(-101, 102, "Соня", "Друзья", draft=True, setup_now=t + 599)
        with self.assertRaisesRegex(StoreError, "draft_expired"):
            store.activate_group_draft(abandoned.id, 101, t + 600)
        claimed = store.create_group_game(-101, 102, "Соня", "Друзья", draft=True, setup_now=t + 600)
        self.assertNotEqual(abandoned.id, claimed.id)
        store.activate_group_draft(claimed.id, 102, t + 601)
        with self.assertRaisesRegex(StoreError, "group_busy"):
            store.create_group_game(-101, 103, "Лера", "Друзья", draft=True, setup_now=t + 9000)
        self.assertEqual(store.get_game(claimed.id, 102).owner_id, 102)
        store.close()
