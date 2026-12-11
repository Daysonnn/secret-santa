"""Operate only on temporary databases with fictional fixtures."""
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from santa_bot.backup import backup_database
from santa_bot.store import Store


class BackupTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.source = self.base / "source.sqlite3"
        self.copy = self.base / "copy.sqlite3"

    def test_running_wal_snapshot_is_independent_and_private(self):
        with closing(sqlite3.connect(self.source)) as src:
            src.execute("PRAGMA journal_mode=WAL")
            src.execute("PRAGMA wal_autocheckpoint=0")
            src.execute("CREATE TABLE fixture(value TEXT NOT NULL)")
            src.execute("INSERT INTO fixture VALUES (?)", ("Полезная книга",))
            src.commit()
            backup_database(self.source, self.copy)
            src.execute("INSERT INTO fixture VALUES (?)", ("Изменение после снимка",))
            src.commit()
        self.assertFalse(Path(str(self.copy) + "-wal").exists())
        with closing(sqlite3.connect(self.copy)) as dst:
            self.assertEqual(dst.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
            self.assertEqual(dst.execute("SELECT value FROM fixture").fetchall(), [("Полезная книга",)])
        if os.name == "posix":
            self.assertEqual(self.copy.stat().st_mode & 0o777, 0o600)

    def test_fsync_uses_writable_staged_handle(self):
        with closing(sqlite3.connect(self.source)) as src:
            src.execute("CREATE TABLE fixture(value TEXT)")
        real_open = Path.open
        handles = []

        def observe_open(path, *args, **kwargs):
            handle = real_open(path, *args, **kwargs)
            if path.name == "snapshot.sqlite3":
                handles.append(handle.writable())
            return handle

        with patch.object(Path, "open", observe_open):
            backup_database(self.source, self.copy)
        self.assertEqual(handles, [True])
        self.assertTrue(self.copy.is_file())

    def test_fsync_failure_publishes_nothing(self):
        with closing(sqlite3.connect(self.source)) as src:
            src.execute("CREATE TABLE fixture(value TEXT)")
        with patch("santa_bot.backup.os.fsync", side_effect=OSError("test I/O failure")):
            with self.assertRaises(OSError):
                backup_database(self.source, self.copy)
        self.assertFalse(self.copy.exists())
        self.assertFalse(list(self.base.glob(".santa-backup-*")))

    def test_refuses_to_replace_an_existing_copy(self):
        with closing(sqlite3.connect(self.source)) as src:
            src.execute("CREATE TABLE fixture(value TEXT)")
        self.copy.write_bytes(b"keep existing copy")
        with self.assertRaises(FileExistsError):
            backup_database(self.source, self.copy)
        self.assertEqual(self.copy.read_bytes(), b"keep existing copy")

    def test_cli_without_token(self):
        with closing(sqlite3.connect(self.source)) as src:
            src.execute("CREATE TABLE fixture(value TEXT)")
        env = dict(os.environ)
        env.pop("BOT_TOKEN", None)
        run = subprocess.run([sys.executable, "-m", "santa_bot.backup", "--source",
                              str(self.source), str(self.copy)], env=env, capture_output=True, timeout=10)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertTrue(self.copy.is_file())

    def test_snapshot_reopens_as_a_complete_bot_database(self):
        with closing(Store(self.source)) as live:
            game = live.create_game(101, "Саша", "Друзья")
            for uid, name in ((102, "Лера"), (103, "Максим")):
                live.join_game(game.invite_token, uid, name)
            live.set_wish(game.id, 102, "Чай")
            live.mark_dm_ready(101)
            live.draw_game(game.id, 101)
            expected = live.my_gift(game.id, 101)
            backup_database(self.source, self.copy)
        with closing(Store(self.copy)) as restored:
            self.assertEqual(restored.my_gift(game.id, 101), expected)
            self.assertEqual(restored.claim_delivery(1).game_id, game.id)
