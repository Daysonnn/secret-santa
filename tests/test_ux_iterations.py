"""User journeys through Telegram-style updates, using a local transport."""
import tempfile
import time
import unittest
from pathlib import Path

from santa_bot.app import BotApp
from santa_bot.store import Store
from tools.demo import Conversation, LocalTransport


class UXJourneyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(Path(tmp.name) / "ux.sqlite")
        self.addCleanup(self.store.close)
        self.tg = LocalTransport()
        self.now = int(time.time())
        self.app = BotApp(self.store, self.tg, "LocalSantaDemoBot", clock=lambda: self.now + 2 * self.ui.n)
        self.ui = Conversation(self.app)
        self.game = self.store.create_game(101, "Саша", "Игра дома")
        self.store.join_game(self.game.invite_token, 102, "Лера")
        self.store.join_game(self.game.invite_token, 103, "Максим")
        self.gid = self.game.id

    def labels(self):
        return {b["text"]: b.get("callback_data") for row in self.tg.sent[-1]["keyboard"] for b in row}

    def test_wish_save_cancel_and_back_return_to_copyable_private_card(self):
        gid = self.gid
        self.ui.press(102, "Лера", f"wish_edit:{gid}")
        self.assertIn("Назад к пожеланиям", self.labels())
        self.ui.send(102, "Лера", "Чай")
        self.assertFalse(self.tg.sent[-1]["protected"])
        self.assertIn("Чай", self.tg.sent[-1]["text"])
        self.assertNotIn("photo", self.tg.sent[-1])
        self.ui.press(102, "Лера", self.labels()["Лучше не дарить"])
        self.ui.send(102, "Лера", "/cancel")
        self.assertIn("Без изменений", self.tg.sent[-1]["text"])
        self.assertFalse(self.tg.sent[-1]["protected"])
        self.ui.press(102, "Лера", self.labels()["Лучше не дарить"])
        self.ui.press(102, "Лера", self.labels()["Назад к пожеланиям"])
        self.ui.send(102, "Лера", "Не сохранять после выхода")
        self.assertEqual(self.store.get_avoid(gid, 102), "")

    def test_schedule_can_be_entered_in_moscow_time_and_returns_to_game(self):
        from datetime import datetime, timedelta, timezone
        from santa_bot.app import local_date
        gid = self.gid
        zone = timezone(timedelta(hours=3))
        dt = datetime.fromtimestamp(self.now + 1800, zone)
        text = dt.strftime("%d.%m.%Y %H:%M")
        self.ui.press(101, "Саша", f"schedule:{gid}")
        self.assertIn("К игре", self.labels())
        self.ui.send(101, "Саша", text)
        self.assertEqual(self.store.get_game(gid, 101).draw_at, local_date(text, self.now))
        self.assertIn(dt.strftime("%d.%m.%Y в %H:%M МСК"), self.tg.sent[-1]["text"])
        self.assertIn("<tg-time", self.tg.sent[-1]["rich_html"])
        self.assertIn("Изменить время", self.labels())
        self.ui.press(101, "Саша", self.labels()["Изменить время"])
        self.ui.send(101, "Саша", "/cancel")
        self.assertIn("Жеребьёвка:", self.tg.sent[-1]["text"])
        self.ui.press(101, "Саша", self.labels()["Снять расписание"])
        self.assertIsNone(self.store.get_game(gid, 101).draw_at)
        self.assertIn("Время жеребьёвки", self.labels())

    def test_staff_swap_same_count_requires_new_scoped_confirmation(self):
        gid = self.gid
        self.ui.press(101, "Саша", f"confirm:{gid}")
        original = self.labels()["Распределить имена"]
        self.store.leave_game(gid, 103)
        self.store.join_game(self.game.invite_token, 104, "Соня")
        self.ui.press(101, "Саша", original)
        self.assertIn("Состав изменился", self.tg.sent[-1]["text"])
        self.assertEqual(self.store.get_game(gid, 101).state, "open")
        renewed = self.labels()["Распределить имена"]
        self.assertNotEqual(original, renewed)
        self.ui.press(101, "Саша", original)
        self.assertEqual(self.store.get_game(gid, 101).state, "open")
        self.ui.press(101, "Саша", renewed)
        self.assertEqual(self.store.get_game(gid, 101).state, "drawn")

    def test_unworkable_exclusion_links_directly_to_edit_and_disappears_after_draw(self):
        gid = self.gid
        self.store.set_exclusion(gid, 101, 102, 103)
        self.ui.press(101, "Саша", f"confirm:{gid}")
        self.ui.press(101, "Саша", self.labels()["Распределить имена"])
        self.ui.press(101, "Саша", self.labels()["Изменить исключения"])
        remove = next(action for text, action in self.labels().items() if text.startswith("Убрать:"))
        self.ui.press(101, "Саша", remove)
        self.assertEqual(self.store.list_exclusions(gid, 101), [])
        self.ui.press(101, "Саша", f"confirm:{gid}")
        self.ui.press(101, "Саша", self.labels()["Распределить имена"])
        self.ui.press(101, "Саша", f"exclude:{gid}")
        self.assertNotIn("Добавить исключение", self.labels())

    def test_similar_names_can_be_told_apart_when_removing_exclusions(self):
        for uid in (104, 105):
            self.store.join_game(self.game.invite_token, uid, "Александр Александрович " + str(uid))
            self.store.set_exclusion(self.gid, 101, 101, uid)
        self.ui.press(101, "Саша", f"exclude:{self.gid}")
        choices = [value for label, value in self.labels().items() if label.startswith("Убрать:")]
        self.assertEqual(len(choices), 2)
        for uid in (104, 105):
            self.assertIn("Александр Александрович " + str(uid), self.tg.sent[-1]["text"])
        self.ui.press(101, "Саша", choices[1])
        self.assertEqual(self.store.list_exclusions(self.gid, 101), [(101, 104)])

    def test_later_exclusion_pages_can_be_edited_directly(self):
        from itertools import combinations
        gid = self.gid
        for uid in range(104, 109):
            self.store.join_game(self.game.invite_token, uid, str(uid))
        for a, b in list(combinations(range(101, 109), 2))[:21]:
            self.store.set_exclusion(gid, 101, a, b)
        self.ui.press(101, "Саша", f"exclude:{gid}")
        self.ui.press(101, "Саша", self.labels()["Дальше"])
        buttons = [action for text, action in self.labels().items() if text.startswith("Убрать:")]
        self.assertEqual(len(buttons), 9)
        self.ui.press(101, "Саша", buttons[-1])
        self.assertEqual(len(self.store.list_exclusions(gid, 101)), 20)
        self.assertIn("Пары 13–20 из 20", self.tg.sent[-1]["text"])

    def test_mygift_goes_to_waiting_game_then_directly_to_copyable_private_result(self):
        gid = self.gid
        self.ui.send(102, "Лера", "/mygift")
        self.assertIn("Имена ещё не распределены", self.tg.sent[-1]["text"])
        self.assertEqual(self.labels(), {"К игре": f"g:{gid}"})
        self.store.draw_game(gid, 101)
        self.ui.send(102, "Лера", "/mygift")
        self.assertFalse(self.tg.sent[-1]["protected"])
        self.assertIn("Кому ты даришь:", self.tg.sent[-1]["text"])
        self.assertEqual(self.tg.sent[-1]["to"], 102)

    def test_clear_controls_only_appear_in_editor_or_on_demand(self):
        gid = self.gid
        self.store.set_wish(gid, 102, "Кофе")
        self.store.set_avoid(gid, 102, "Свечи")
        self.ui.press(102, "Лера", f"wish:{gid}")
        self.assertEqual(set(self.labels()), {"Хочу получить", "Лучше не дарить", "К игре"})
        self.ui.press(102, "Лера", self.labels()["Хочу получить"])
        self.ui.press(102, "Лера", self.labels()["Очистить поле"])
        self.assertEqual(self.store.get_wish(gid, 102), "")
        self.assertEqual(self.store.get_avoid(gid, 102), "Свечи")
        self.store.draw_game(gid, 101)
        self.ui.press(102, "Лера", f"wish:{gid}")
        self.ui.press(102, "Лера", self.labels()["Удалить пожелание"])
        self.assertNotIn("Удалить «хочу»", self.labels())
        self.ui.press(102, "Лера", self.labels()["Удалить «не хочу»"])
        self.assertEqual(self.store.get_avoid(gid, 102), "")
