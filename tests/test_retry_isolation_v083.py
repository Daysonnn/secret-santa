import threading
import unittest
from unittest.mock import Mock, patch

from santa_bot.dispatch import run
from santa_bot.telegram import ApiError, Cursor, TelegramClient


def event(n, actor, chat=None):
    return {"update_id": n, "message": {"from": {"id": actor}, "chat": {"id": chat or actor}}}


class Fixture:
    def __init__(self, items, *, ending=None):
        self.items = items
        self.halt = threading.Event()
        self.ending = ending if ending is not None else items[-1]["update_id"] + 1
        self.offsets = []

    def updates(self, offset):
        self.offsets.append(offset)
        if offset == self.ending:
            self.halt.set()
        return [v for v in self.items if offset is None or v["update_id"] >= offset]

    def run(self, factory, cursor):
        run(self, factory, cursor, stopped=self.halt.is_set, wait=self.halt.wait, halt=self.halt.set)


class IsolationTests(unittest.TestCase):
    def setUp(self):
        self.cur = Cursor(":memory:", 1)
        self.addCleanup(self.cur.close)

    def test_slow_chat_does_not_block_other_arriving_in_next_poll_and_fifo(self):
        # A1 gets a definite retry_after=30. Fake time advances only when B
        # finishes, making this stronger than a wall-clock-duration assertion.
        a_blocked, b_replied = threading.Event(), threading.Event()
        fx = Fixture([event(50, 1), event(51, 1), event(52, 2)])
        original = fx.updates
        fx.updates = lambda off: original(off)[:3 if a_blocked.is_set() else 1]
        seen, sent = [], []
        token = '123:' + 'X' * 24
        def wait_429(seconds):
            self.assertEqual(seconds, 30)
            a_blocked.set()
            self.assertTrue(b_replied.wait(5), "unrelated chat stayed blocked")
            return False
        client = TelegramClient(token, opener=Mock(), wait=wait_429)
        attempts = 0
        def call(method, data):
            nonlocal attempts
            if data['chat_id'] == 1 and attempts == 0:
                attempts += 1
                raise ApiError(429, 30)
            sent.append(data['text'])
            if data['chat_id'] == 2:
                b_replied.set()
            return {'message_id': 3}
        client._call = call
        class App:
            def handle(self, update):
                n = update['update_id']
                seen.append(n)
                client.send(update['message']['from']['id'], str(n))
        fx.run(App, self.cur)
        self.assertEqual(seen, [50, 52, 51])
        self.assertEqual(sent, ['52', '50', '51'])
        self.assertEqual(self.cur.get(), 53)
        self.assertNotIn(51, fx.offsets[:2])

    def test_recovered_completion_ids_do_not_replay_already_processed_later_chat(self):
        self.cur.mark_complete(63)
        seen = []
        fx = Fixture([event(60, 1), event(63, 2)])
        app = Mock()
        app.handle.side_effect = lambda u: seen.append(u['update_id'])
        fx.run(lambda: app, self.cur)
        self.assertEqual(seen, [60])
        self.assertEqual(self.cur.get(), 64)
        self.assertFalse(self.cur.completed())

    def test_ambiguous_network_does_not_resend_or_replay_domain(self):
        client = TelegramClient('123:'+'Y'*24, opener=Mock(), wait=Mock())
        client._call = Mock(side_effect=ApiError(502))
        app = Mock()
        app.handle.side_effect = lambda _: client.send(1, 'fictional')
        Fixture([event(11, 1)]).run(lambda: app, self.cur)
        self.assertEqual(app.handle.call_count, 1)
        self.assertEqual(client._call.call_count, 1)
        client._wait.assert_not_called()
        self.assertEqual(self.cur.get(), 12)

    def test_interactive_retry_budget_without_breaking_flood_limit(self):
        for seconds, attempts in ((2, 3), (61, 1)):
            with self.subTest(seconds=seconds):
                pause = Mock(return_value=False)
                client = TelegramClient('123:'+'Y'*24, opener=Mock(), wait=pause)
                client._call = Mock(side_effect=ApiError(429, seconds))
                with self.assertRaises(ApiError):
                    client.send(1, 'fictional')
                self.assertEqual(client._call.call_count, attempts)
                self.assertEqual([x.args[0] for x in pause.call_args_list], [seconds]*(attempts-1))

    def test_shared_group_and_actor_remain_ordered(self):
        origin = [event(22, 1, -8), event(23, 2, -8), event(24, 2, 2)]
        seen, actors = [], []
        class App:
            def handle(self, update):
                seen.append(update['update_id'])
                actors.append(self)
        Fixture(origin).run(App, self.cur)
        self.assertEqual(seen, [22,23,24])
        self.assertIsNot(actors[0], actors[1])
        self.assertIs(actors[1], actors[2])
