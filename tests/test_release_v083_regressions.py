"""Release criteria independent of transport implementations; only invented participants."""
from contextlib import closing
from unittest import TestCase
from unittest.mock import patch

from santa_bot.app import BotApp
from santa_bot.store import Store
from tools.demo import LocalTransport


class Capture(LocalTransport):
    def __init__(self):
        super().__init__()
        self.owner_updates = []
        self.public_updates = []

    def update_owner_card(self, chat, mid, kind, body, html, keys, photo):
        self.owner_updates.append((chat, mid))

    def update_group_card(self, chat, mid, kind, body, html, keys, photo):
        self.public_updates.append((chat, mid, body))


def linked(store, owner):
    g = store.create_group_game(-owner, owner, "Организатор", "Новый год", draft=True)
    store.change_publication(g.id, owner, previous="draft", next_state="publishing")
    store.remember_group_post(g.id, owner, owner + 100, 'rich')
    store.change_publication(g.id, owner, previous="publishing", next_state="live")
    store.remember_owner_card(g.id, owner, owner + 200, 'rich')
    return g


class ReleaseRegressions(TestCase):
    def test_owner_card_disappearing_does_not_cancel_next_games_edit(self):
        with closing(Store(":memory:")) as st:
            first, second = linked(st, 71), linked(st, 81)
            wire = Capture()
            app = BotApp(st, wire, "FixtureSantaBot")
            original = st.owner_card

            def race(gid):
                row = original(gid)
                if gid == first.id and row:
                    st.delete_game(gid, 71)
                return row

            st.queue_owner_card_refresh(first.id)
            st.queue_owner_card_refresh(second.id)
            with patch.object(st, "owner_card", side_effect=race):
                app.sync_cards()
            self.assertEqual(wire.owner_updates, [(81, 281)])
            self.assertFalse(wire.public_updates)
            self.assertEqual(st.get_game(second.id, 81).owner_id, 81)

    def test_late_public_edit_confirmation_keeps_newer_roster_dirty(self):
        with closing(Store(":memory:")) as st:
            g = linked(st, 71)
            st.join_game(g.invite_token, 72, "Второй")
            sent = st.group_post(g.id)
            self.assertEqual(sent["member_count"], 2)
            st.join_game(g.invite_token, 73, "Третий")
            st.finish_group_edit(sent)
            self.assertIn(g.id, st.stale_group_posts(1_800_000_000))
            st.finish_group_edit(st.group_post(g.id))
            self.assertNotIn(g.id, st.stale_group_posts(1_800_000_001))

    def test_draw_has_one_final_public_edit_no_private_content(self):
        with closing(Store(":memory:")) as st:
            g = linked(st, 71)
            for uid in (72, 73):
                st.join_game(g.invite_token, uid, "Скрытое имя " + str(uid))
                st.set_wish(g.id, uid, "Личное пожелание")
            st.finish_group_edit(st.group_post(g.id))
            self.assertTrue(st.draw_game(g.id, 71))
            wire = Capture()
            app = BotApp(st, wire, "FixtureSantaBot")
            app.sync_cards()
            app.sync_cards()
            self.assertEqual(len(wire.public_updates), 1)
            public = wire.public_updates[0][2]
            self.assertIn("закрыт", public)
            self.assertNotIn("Личное пожелание", public)
            self.assertNotIn("Скрытое имя", public)
            self.assertFalse(st.draw_game(g.id, 71))

    def test_idle_group_post_scan_does_not_scale_with_history(self):
        # Count SQLite VM work, not machine-dependent wall-clock time. Exercise
        # the production query via Store, not a separately maintained SQL copy.
        with closing(Store(":memory:")) as st:
            def work():
                steps = 0
                def step():
                    nonlocal steps
                    steps += 1
                    return 0
                connect = st._connect
                def traced():
                    db = connect()
                    db.set_progress_handler(step, 1)
                    return db
                with patch.object(st, "_connect", side_effect=traced):
                    self.assertEqual(st.stale_group_posts(2_000_000_000), [])
                return steps
            baseline = work()
            with st._transaction(write=True) as db:
                db.executemany("INSERT INTO games(id,title,owner_id,invite_token,state) VALUES (?,'done',?,?,'drawn')",
                               ((i, i, str(i)) for i in range(1, 257)))
                db.executemany("INSERT INTO members(game_id,user_id,display_name) VALUES (?,?, 'Old')",
                               ((i, uid) for i in range(1, 257) for uid in range(1, 11)))
                db.executemany("INSERT INTO group_posts VALUES (?,1,'rich',10,'drawn',0)", ((i,) for i in range(1, 257)))
            self.assertLessEqual(work(), baseline+30)

    def test_real_gift_outbox_paces_ready_recipients_and_respects_429(self):
        from santa_bot.telegram import ApiError
        with closing(Store(":memory:")) as st:
            g = linked(st, 71)
            for uid in range(72, 81):
                st.join_game(g.invite_token, uid, f"Игрок {uid}")
            for uid in range(71, 81):
                st.mark_dm_ready(uid)
            st.draw_game(g.id, 71)
            # Fake clock starts after the DB's real wallclock (used to enqueue).
            elapsed, attempts, accepted = [0.0], [], []
            def wait(n):
                self.assertGreaterEqual(n, 0)
                elapsed[0] += n
                return False
            wire = Capture()
            def send_once(uid, *args, **kwargs):
                attempts.append((uid, elapsed[0]))
                if len(attempts) == 2:
                    raise ApiError(429, 30)
                accepted.append(uid)
                return {"message_id": len(accepted)}
            wire.send_rich = send_once
            app = BotApp(st, wire, "FixtureSantaBot", delivery_wait=wait,
                         clock=lambda: 2_000_000_000+elapsed[0], monotonic=lambda: elapsed[0])
            self.assertEqual(app.flush_deliveries(), 30.0)
            self.assertEqual(len(attempts), 2)
            wait(30)
            self.assertIsNone(app.flush_deliveries())
            self.assertCountEqual(accepted, range(71, 81))
            self.assertEqual(attempts[1][0], next(i for i, t in attempts[2:] if i == attempts[1][0]))
            self.assertGreaterEqual(attempts[2][1]-attempts[1][1], 29.999)
            for (_, before), (_, after) in zip(attempts, attempts[1:]):
                self.assertGreaterEqual(after-before, .0999)
            # No extra 1 s gap inserted after each 3 sends; 10 real deliveries
            # plus the first rejected call fit under 1.1 s of simulated send time.
            self.assertLess(elapsed[0]-30, 1.1)
            app.flush_deliveries()
            self.assertEqual(len(attempts), 11)
