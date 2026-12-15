"""Normal, opt-in user journeys. No network or existing accounts/databases."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from santa_bot.app import BotApp
from santa_bot.store import Store
from tools.demo import Conversation, LocalTransport


class AppAuditTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.store = Store(Path(tmp) / 'audit.sqlite')
        self.addCleanup(self.store.close)
        self.tg = LocalTransport()
        self.app = BotApp(self.store, self.tg, 'LocalSantaDemoBot', clock=lambda: 4000 + 2 * self.ui.n)
        self.ui = Conversation(self.app)

    def test_preview_is_just_a_preview_and_start_is_idempotent(self):
        with patch.object(self.store, 'mark_dm_ready', wraps=self.store.mark_dm_ready) as mark:
            self.ui.send(102, 'Лера', '/preview')
            self.ui.press(102, 'Лера', 'preview:letter')
            self.ui.send(102, 'Лера', '/privacy')
            mark.assert_not_called()
            self.ui.send(102, 'Лера', '/start')
            self.ui.send(102, 'Лера', '/start')
            mark.assert_called_once_with(102)

    def test_group_join_records_consent_only_after_entry(self):
        self.ui.send(101, 'Саша', '/santa', group=True)
        game = self.store.list_games(101)[0]
        self.ui.press(101, 'Саша', f'publish:{game.id}')
        with patch.object(self.store, 'mark_dm_ready', wraps=self.store.mark_dm_ready) as mark:
            self.ui.send(102, 'Лера', '/start g_' + game.invite_token)
            mark.assert_not_called()
            self.ui.press(102, 'Лера', 'j:' + game.invite_token)
            self.ui.press(102, 'Лера', f'wish:{game.id}')
            mark.assert_called_once_with(102)

    def test_reopening_wish_sheet_finishes_text_entry(self):
        game = self.store.create_game(101, 'Саша', 'Дома')
        self.ui.press(101, 'Саша', f'wish_edit:{game.id}')
        self.ui.press(101, 'Саша', f'wish:{game.id}')
        self.assertFalse(self.tg.sent[-1]['protected'])
        self.assertNotIn(101, self.app.pending)

    def test_each_destructive_prompt_has_its_own_scoped_confirmation(self):
        game = self.store.create_game(101, 'Саша', 'Дома')
        self.store.join_game(game.invite_token, 102, 'Лера')
        for uid, name, action in ((102, 'Лера', 'leave'), (101, 'Саша', 'delete')):
            self.ui.press(uid, name, f'{action}_ask:{game.id}')
            first = self.tg.sent[-1]['keyboard'][0][0]['callback_data']
            self.ui.press(uid, name, f'{action}_ask:{game.id}')
            current = self.tg.sent[-1]['keyboard'][0][0]['callback_data']
            self.assertNotEqual(first, current)
            self.assertEqual(len(current.split(':')), 3)
            self.ui.press(uid, name, current)
            self.assertEqual(self.store.list_games(uid), [])

    def test_history_pages_do_not_load_the_full_list(self):
        for i in range(10):
            game = self.store.create_game(101, 'Саша', f'Зима {i}')
            self.store.join_game(game.invite_token, 102, 'Лера')
            self.store.join_game(game.invite_token, 103, 'Максим')
            self.store.draw_game(game.id, 101)
        with patch.object(self.store, 'list_games', side_effect=AssertionError('unbounded list')):
            self.ui.send(102, 'Лера', '/games')
            next_page = next(b['callback_data'] for row in self.tg.sent[-1]['keyboard'] for b in row if b['text'] == 'Дальше')
            self.ui.press(102, 'Лера', next_page)
            labels = [b['text'] for row in self.tg.sent[-1]['keyboard'] for b in row]
            self.assertIn('Назад', labels)
            self.assertNotIn('Дальше', labels)
