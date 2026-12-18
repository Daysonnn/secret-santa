"""Private, transactional storage for independent gift exchanges. No Telegram I/O."""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager, closing
from dataclasses import dataclass, field
import os
from pathlib import Path
import re
import secrets
import sqlite3
import time
import unicodedata

from .draw import ImpossibleDraw, MAX_CONSTRAINED, make_assignments
from .settings import SETTINGS_SCHEMA, SettingsMixin

MIN_MEMBERS = 3
MAX_MEMBERS = 100
MAX_OPEN_GAMES = 5
MAX_TITLE = 64
MAX_NAME = 128
MAX_WISH = 500
DELIVERY_ATTEMPTS = 5
LEASE_SECONDS = 120
_DISCARD_NOTICE = f"attempt>={DELIVERY_ATTEMPTS} OR (was_filled=0 AND filled=0)"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS games (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    owner_id INTEGER NOT NULL,
    invite_token TEXT NOT NULL UNIQUE,
    request_id INTEGER,
    state TEXT NOT NULL DEFAULT 'open' CHECK (state IN ('open','drawn')),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    drawn_at TEXT,
    draw_at INTEGER,
    schedule_failed INTEGER NOT NULL DEFAULT 0 CHECK (schedule_failed IN (0,1)),
    UNIQUE (owner_id, request_id)
);
CREATE INDEX IF NOT EXISTS games_owner_state ON games(owner_id, state);
CREATE TABLE IF NOT EXISTS members (
    game_id INTEGER NOT NULL REFERENCES games(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL,
    display_name TEXT NOT NULL,
    wish TEXT NOT NULL DEFAULT '',
    joined_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (game_id, user_id)
);
CREATE INDEX IF NOT EXISTS members_by_user ON members(user_id, game_id);
CREATE TABLE IF NOT EXISTS assignments (
    game_id INTEGER NOT NULL,
    giver INTEGER NOT NULL,
    recipient INTEGER NOT NULL CHECK (recipient != giver),
    PRIMARY KEY (game_id, giver), UNIQUE (game_id, recipient),
    FOREIGN KEY (game_id, giver) REFERENCES members(game_id, user_id) ON DELETE CASCADE,
    FOREIGN KEY (game_id, recipient) REFERENCES members(game_id, user_id) ON DELETE CASCADE
);
"""

_GROUP_AND_OUTBOX_SCHEMA = """
CREATE UNIQUE INDEX IF NOT EXISTS games_one_open_per_group
  ON games(group_id) WHERE group_id IS NOT NULL AND state='open';
CREATE TABLE IF NOT EXISTS group_requests (
  group_id INTEGER NOT NULL,
  request_id INTEGER NOT NULL,
  game_id INTEGER NOT NULL REFERENCES games(id) ON DELETE CASCADE,
  PRIMARY KEY (group_id,request_id)
);
CREATE TABLE IF NOT EXISTS dm_ready (user_id INTEGER PRIMARY KEY CHECK(user_id>0));
CREATE TABLE IF NOT EXISTS deliveries (
  game_id INTEGER NOT NULL, giver INTEGER NOT NULL CHECK(giver>0),
  state TEXT NOT NULL DEFAULT 'waiting' CHECK(state IN ('waiting','leased','sent','dead')),
  next_at INTEGER NOT NULL DEFAULT 0, attempt INTEGER NOT NULL DEFAULT 0,
  lease_until INTEGER, token TEXT,
  PRIMARY KEY (game_id,giver),
  FOREIGN KEY (game_id,giver) REFERENCES assignments(game_id,giver) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS deliveries_wait ON deliveries(next_at,game_id,giver) WHERE state='waiting';
CREATE INDEX IF NOT EXISTS deliveries_lease ON deliveries(lease_until) WHERE state='leased';
"""


class StoreError(ValueError):
    """Safe machine-readable domain error; never includes invitations or user data."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class Game:
    id: int
    title: str
    owner_id: int
    state: str
    invite_token: str = field(repr=False)
    member_count: int
    draw_at: int | None = None
    schedule_failed: bool = False
    group_id: int | None = None
    schedule_failure_reason: str | None = None
    publication: str = "live"


@dataclass(frozen=True)
class Member:
    user_id: int
    display_name: str


@dataclass(frozen=True)
class Gift:
    display_name: str
    wish: str = field(repr=False)
    avoid: str = field(default='', repr=False)


@dataclass(frozen=True)
class WishNotice:
    field: str
    was_filled: bool
    filled: bool
    revision: int


@dataclass(frozen=True)
class Delivery:
    game_id: int
    user_id: int
    claim_token: str = field(repr=False)
    attempt: int
    notice: WishNotice | None = None


def _identifier(value: int, *, zero: bool = False) -> int:
    if type(value) is not int or not (int(not zero) <= value <= 2**63 - 1):
        raise StoreError("invalid_input")
    return value


def _text(value: str, maximum: int, *, multiline: bool = False) -> str:
    if not isinstance(value, str):
        raise StoreError("invalid_input")
    value = unicodedata.normalize("NFC", value.strip())
    if (not value and not multiline) or len(value) > maximum:
        raise StoreError("invalid_input")
    for ch in value:
        if multiline and ch == "\n":
            continue
        if unicodedata.category(ch) in {"Cc", "Cs", "Zl", "Zp"} or ch in "\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069":
            raise StoreError("invalid_input")
    return value


class Store(SettingsMixin):
    """One connection per operation; publication and membership changes serialize."""

    def __init__(self, path: str | os.PathLike[str]):
        self._memory = str(path) == ":memory:"
        self._anchor: sqlite3.Connection | None = None
        if self._memory:
            self._path = f"file:santa-{secrets.token_hex(16)}?mode=memory&cache=shared"
            self._anchor = self._connect()
        else:
            db_path = Path(path)
            db_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            # New data and SQLite sidecars should not be world-readable.
            fd = os.open(db_path, os.O_CREAT | os.O_RDWR, 0o600)
            os.close(fd)
            self._path = str(db_path)
        with closing(self._connect()) as db:
            if not self._memory:
                db.execute("PRAGMA journal_mode=WAL")
            db.execute("BEGIN IMMEDIATE")
            with db:
                version = db.execute("PRAGMA user_version").fetchone()[0]
                if version not in (0, 1, 2, 3, 4, 5):
                    raise RuntimeError("Unsupported database schema version")
                if version == 0:
                    for statement in _SCHEMA.split(";"):
                        if statement.strip():
                            db.execute(statement)
                elif version == 1:
                    db.execute("ALTER TABLE games ADD COLUMN draw_at INTEGER")
                    db.execute("ALTER TABLE games ADD COLUMN schedule_failed INTEGER NOT NULL DEFAULT 0")
                db.execute("CREATE INDEX IF NOT EXISTS games_due ON games(draw_at) WHERE state='open' AND draw_at IS NOT NULL")
                if version < 3:
                    db.execute("ALTER TABLE games ADD COLUMN group_id INTEGER CHECK(group_id < 0)")
                    for statement in _GROUP_AND_OUTBOX_SCHEMA.split(";"):
                        if statement.strip():
                            db.execute(statement)
                if version < 4:
                    db.execute("ALTER TABLE members ADD COLUMN avoid TEXT NOT NULL DEFAULT ''")
                    db.execute("ALTER TABLE games ADD COLUMN schedule_failure_reason TEXT")
                    for statement in SETTINGS_SCHEMA:
                        db.execute(statement)
                # Additive covering/FK indexes are safe for existing v4
                # installations and readable by the previous binary.
                db.execute("CREATE INDEX IF NOT EXISTS group_requests_game ON group_requests(game_id)")
                if version < 5:
                    db.execute("""ALTER TABLE games ADD COLUMN publication TEXT NOT NULL DEFAULT 'live'
                                  CHECK(publication IN ('draft','publishing','live'))""")
                    db.execute("PRAGMA user_version=5")
                # Additive on v5: leave the original result outbox and old draws untouched.
                db.execute("""CREATE TABLE IF NOT EXISTS wish_notices (
                    game_id INTEGER NOT NULL, giver INTEGER NOT NULL CHECK(giver>0),
                    field TEXT NOT NULL CHECK(field IN ('wish','avoid')),
                    was_filled INTEGER NOT NULL, filled INTEGER NOT NULL,
                    revision INTEGER NOT NULL DEFAULT 1, attempt INTEGER NOT NULL DEFAULT 0,
                    next_at INTEGER NOT NULL DEFAULT 0, token TEXT,
                    PRIMARY KEY (game_id,giver,field),
                    FOREIGN KEY (game_id,giver) REFERENCES assignments(game_id,giver) ON DELETE CASCADE
                )""")
                db.execute("""CREATE INDEX IF NOT EXISTS wish_notices_due
                              ON wish_notices(next_at,game_id,giver,field)""")
                db.execute(f"""CREATE INDEX IF NOT EXISTS wish_notices_discard
                               ON wish_notices(next_at) WHERE {_DISCARD_NOTICE}""")
                db.execute("""CREATE TABLE IF NOT EXISTS group_posts (
                    game_id INTEGER PRIMARY KEY REFERENCES games(id) ON DELETE CASCADE,
                    message_id INTEGER NOT NULL CHECK(message_id > 0),
                    kind TEXT NOT NULL CHECK(kind IN ('rich', 'photo', 'text')),
                    shown_count INTEGER NOT NULL,
                    shown_state TEXT NOT NULL,
                    retry_at INTEGER NOT NULL DEFAULT 0
                )""")
                db.execute("""CREATE TABLE IF NOT EXISTS group_reservations (
                    game_id INTEGER PRIMARY KEY REFERENCES games(id) ON DELETE CASCADE,
                    expires_at INTEGER NOT NULL
                )""")
                db.execute("""CREATE TABLE IF NOT EXISTS owner_cards (
                    game_id INTEGER PRIMARY KEY REFERENCES games(id) ON DELETE CASCADE,
                    message_id INTEGER NOT NULL CHECK(message_id > 0),
                    kind TEXT NOT NULL CHECK(kind IN ('rich', 'photo', 'text'))
                )""")
                db.execute("""CREATE TABLE IF NOT EXISTS owner_card_refresh (
                    game_id INTEGER PRIMARY KEY REFERENCES owner_cards(game_id) ON DELETE CASCADE,
                    retry_at INTEGER NOT NULL
                )""")
                if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='group_post_dirty'").fetchone() is None:
                    db.execute("""CREATE TABLE group_post_dirty (
                        game_id INTEGER PRIMARY KEY REFERENCES group_posts(game_id) ON DELETE CASCADE,
                        revision INTEGER NOT NULL
                    )""")
                    # Once on upgrade: enqueue only old posts that already need a refresh.
                    db.execute("""INSERT INTO group_post_dirty
                        SELECT p.game_id,1 FROM group_posts p JOIN games g ON g.id=p.game_id
                        WHERE g.state<>p.shown_state OR p.shown_count<>(
                            SELECT count(*) FROM members WHERE game_id=p.game_id)""")
                for name, event, key, predicate in (
                    ("group_post_join", "INSERT ON members", "NEW.game_id", ""),
                    ("group_post_leave", "DELETE ON members", "OLD.game_id", ""),
                    ("group_post_draw", "UPDATE OF state ON games", "NEW.id", "WHEN NEW.state<>OLD.state"),
                ):
                    db.execute(f"""CREATE TRIGGER IF NOT EXISTS {name} AFTER {event} {predicate}
                        BEGIN
                          INSERT INTO group_post_dirty (game_id, revision)
                          SELECT game_id,1 FROM group_posts WHERE game_id={key}
                          ON CONFLICT(game_id) DO UPDATE SET revision=revision+1;
                        END""")

    def queue_owner_card_refresh(self, game_id: int) -> None:
        with self._transaction(write=True) as db:
            db.execute("""INSERT OR IGNORE INTO owner_card_refresh
                SELECT game_id,0 FROM owner_cards WHERE game_id=?""", (game_id,))

    def pending_owner_cards(self, now: int) -> list[int]:
        with self._transaction() as db:
            return [r[0] for r in db.execute("""SELECT game_id FROM owner_card_refresh
                       WHERE retry_at<=? ORDER BY retry_at,game_id LIMIT 3""", (now,))]

    def claim_owner_card_refresh(self, game_id: int) -> bool:
        with self._transaction(write=True) as db:
            return bool(db.execute("DELETE FROM owner_card_refresh WHERE game_id=?", (game_id,)).rowcount)

    def retry_owner_card_refresh(self, game_id: int, when: int) -> None:
        with self._transaction(write=True) as db:
            db.execute("""INSERT OR IGNORE INTO owner_card_refresh
                   SELECT game_id,? FROM owner_cards WHERE game_id=?""", (when, game_id))

    def remember_owner_card(self, game_id: int, owner: int, message_id: int, kind: str) -> None:
        _identifier(message_id)
        with self._transaction(write=True) as db:
            game = self._game(db, game_id, owner)
            self._owner(game, owner)
            if game.group_id is not None and game.state == 'open':
                db.execute("""INSERT INTO owner_cards VALUES (?,?,?) ON CONFLICT(game_id)
                              DO UPDATE SET message_id=excluded.message_id,kind=excluded.kind""",
                           (game_id, message_id, kind))

    def owner_card(self, game_id: int):
        with self._transaction() as db:
            row = db.execute("""SELECT g.owner_id, c.message_id, c.kind
                FROM owner_cards c JOIN games g ON g.id=c.game_id
                WHERE g.id=? AND g.state='open' AND g.publication='live'""", (game_id,)).fetchone()
            return tuple(row) if row else None

    def activate_group_draft(self, game_id: int, owner: int, now: int) -> None:
        with self._transaction(write=True) as db:
            self._owner(self._game(db, game_id, owner), owner)
            lease = db.execute("SELECT expires_at FROM group_reservations WHERE game_id=?", (game_id,)).fetchone()
            if lease and lease[0] <= now:
                raise StoreError("draft_expired")
            db.execute("DELETE FROM group_reservations WHERE game_id=?", (game_id,))

    def open_group_invite(self, group_id: int) -> str | None:
        with self._transaction() as db:
            row = db.execute("SELECT invite_token FROM games WHERE group_id=? AND state='open' AND publication='live'",
                             (group_id,)).fetchone()
            return row[0] if row else None

    def remember_group_post(self, game_id: int, owner: int, message_id: int, kind: str, *,
                            shown_count: int | None = None) -> None:
        _identifier(message_id)
        with self._transaction(write=True) as db:
            game = self._game(db, game_id, owner)
            self._owner(game, owner)
            if game.group_id is not None and game.publication == 'publishing':
                shown = game.member_count if shown_count is None else shown_count
                db.execute("INSERT OR REPLACE INTO group_posts VALUES (?,?,?,?,?,0)",
                           (game_id, message_id, kind, shown, game.state))
                if shown != game.member_count:
                    db.execute("INSERT INTO group_post_dirty VALUES (?,1)", (game_id,))

    def group_post(self, game_id: int):
        """Bot-internal public card state; never includes attendee identities or wishes."""
        with self._transaction() as db:
            row = db.execute("""SELECT g.id, g.title, g.group_id, g.state, g.invite_token,
                       p.message_id, p.kind, p.shown_count, p.shown_state, p.retry_at, d.revision, m.display_name AS host,
                       (SELECT count(*) FROM members WHERE game_id=g.id) AS member_count
                FROM group_posts p JOIN games g ON g.id=p.game_id
                LEFT JOIN group_post_dirty d ON d.game_id=p.game_id
                JOIN members m ON m.game_id=g.id AND m.user_id=g.owner_id
                WHERE g.id=? AND g.publication IN ('publishing','live')""", (game_id,)).fetchone()
            return dict(row) if row else None

    def stale_group_posts(self, now: int) -> list[int]:
        with self._transaction() as db:
            return [r[0] for r in db.execute("""SELECT p.game_id FROM group_post_dirty d
                CROSS JOIN group_posts p ON p.game_id=d.game_id CROSS JOIN games g ON g.id=d.game_id
                WHERE p.retry_at<=? AND g.publication IN ('publishing','live')
                ORDER BY p.retry_at,p.game_id LIMIT 3""", (now,))]

    def finish_group_edit(self, post: dict, *, retry_at: int = 0, gone: bool = False) -> None:
        key = (post["id"], post["message_id"])
        with self._transaction(write=True) as db:
            if gone:
                db.execute("DELETE FROM group_posts WHERE game_id=? AND message_id=?", key)
            elif retry_at:
                db.execute("UPDATE group_posts SET retry_at=? WHERE game_id=? AND message_id=?", (retry_at, *key))
            else:
                changed = db.execute(
                    "UPDATE group_posts SET shown_count=?,shown_state=?,retry_at=0 WHERE game_id=? AND message_id=?",
                    (post["member_count"], post["state"], *key)).rowcount
                if changed and post["revision"] is not None:
                    db.execute("DELETE FROM group_post_dirty WHERE game_id=? AND revision=?",
                               (post["id"],post["revision"]))

    def close(self) -> None:
        if self._anchor is not None:
            self._anchor.close()
            self._anchor = None

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self._path, isolation_level=None, uri=self._memory, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA secure_delete=ON")
        return db

    @contextmanager
    def _transaction(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            with db:
                yield db

    _VISIBLE_GAMES_SQL = """SELECT g.id, g.title, g.owner_id, g.state, g.draw_at, g.schedule_failed, g.group_id, g.schedule_failure_reason, g.publication,
               CASE WHEN g.owner_id=m.user_id THEN g.invite_token ELSE '' END AS invite_token,
               (SELECT count(*) FROM members WHERE game_id=g.id) AS member_count
               FROM members m JOIN games g ON g.id=m.game_id
               WHERE m.user_id=?"""

    @staticmethod
    def _summary(row: sqlite3.Row) -> Game:
        return Game(**(dict(row) | {"schedule_failed": bool(row["schedule_failed"])}))

    @classmethod
    def _game(cls, db: sqlite3.Connection, game_id: int, actor: int) -> Game:
        row = db.execute(
            cls._VISIBLE_GAMES_SQL + " AND g.id=?",
            (_identifier(actor), _identifier(game_id)),
        ).fetchone()
        if row is None:
            # Missing and unauthorized are intentionally indistinguishable.
            raise StoreError("not_found")
        return cls._summary(row)

    @staticmethod
    def _owner(game: Game, actor: int) -> None:
        if game.owner_id != actor:
            raise StoreError("owner_only")

    def create_game(self, owner_id: int, owner_name: str, title: str, *,
                    request_id: int | None = None) -> Game:
        _identifier(owner_id)
        if request_id is not None:
            _identifier(request_id, zero=True)
        owner_name = _text(owner_name, MAX_NAME)
        title = _text(title, MAX_TITLE)
        with self._transaction(write=True) as db:
            if request_id is not None:
                existing = db.execute(
                    "SELECT id FROM games WHERE owner_id=? AND request_id=?",
                    (owner_id, request_id),
                ).fetchone()
                if existing:
                    return self._game(db, existing[0], owner_id)
            return self._new_game(db, owner_id, owner_name, title, request_id, None)

    def _new_game(self, db: sqlite3.Connection, owner_id: int, owner_name: str, title: str,
                  request_id: int | None, group_id: int | None, *, draft: bool = False) -> Game:
        active = db.execute("SELECT count(*) FROM games WHERE owner_id=? AND state='open'",
                            (owner_id,)).fetchone()[0]
        if active >= MAX_OPEN_GAMES:
            raise StoreError("owner_limit")
        game_id = db.execute(
            "INSERT INTO games(title,owner_id,invite_token,request_id,group_id,publication) VALUES(?,?,?,?,?,?)",
            (title, owner_id, secrets.token_urlsafe(16), request_id, group_id, "draft" if draft else "live"),
        ).lastrowid
        db.execute("INSERT INTO members(game_id,user_id,display_name) VALUES(?,?,?)",
                   (game_id, owner_id, owner_name))
        return self._game(db, game_id, owner_id)

    def create_group_game(self, group_id: int, owner_id: int, owner_name: str, title: str, *,
                          request_id: int | None = None, draft: bool = False, setup_now: int | None = None) -> Game:
        """One open exchange per group; Telegram message IDs are scoped to that chat."""
        if type(group_id) is not int or not -(2**63) <= group_id < 0:
            raise StoreError("invalid_input")
        _identifier(owner_id)
        if request_id is not None:
            _identifier(request_id, zero=True)
        owner_name = _text(owner_name, MAX_NAME)
        title = _text(title, MAX_TITLE)
        if setup_now is not None:
            _identifier(setup_now, zero=True)
        with self._transaction(write=True) as db:
            if setup_now is not None:
                db.execute("""DELETE FROM games WHERE group_id=? AND state='open' AND publication='draft'
                    AND id IN (SELECT game_id FROM group_reservations WHERE expires_at<=?)""",
                           (group_id, setup_now))
            prior = None
            if request_id is not None:
                prior = db.execute("""SELECT g.id,g.owner_id FROM group_requests r
                                      JOIN games g ON g.id=r.game_id
                                      WHERE r.group_id=? AND r.request_id=?""",
                                   (group_id, request_id)).fetchone()
            if prior is None:
                prior = db.execute("SELECT id,owner_id FROM games WHERE group_id=? AND state='open'",
                                   (group_id,)).fetchone()
            if prior is not None:
                if prior["owner_id"] != owner_id:
                    raise StoreError("group_busy")
                game = self._game(db, prior["id"], owner_id)
            else:
                game = self._new_game(db, owner_id, owner_name, title, None, group_id, draft=draft)
                if draft and setup_now is not None:
                    db.execute("INSERT INTO group_reservations VALUES (?,?)", (game.id, setup_now + 600))
            if request_id is not None:
                db.execute("INSERT OR IGNORE INTO group_requests(group_id,request_id,game_id) VALUES(?,?,?)",
                           (group_id, request_id, game.id))
            return game

    def discard_group_draft(self, group_id: int) -> bool:
        """The caller must verify that the actor is a Telegram group admin."""
        if type(group_id) is not int or not -(2**63) <= group_id < 0:
            raise StoreError("invalid_input")
        with self._transaction(write=True) as db:
            return db.execute("""DELETE FROM games
                                 WHERE group_id=? AND state='open' AND publication='draft'""",
                              (group_id,)).rowcount == 1

    def change_publication(self, game_id: int, owner_id: int, *, previous: str, next_state: str) -> bool:
        if (previous, next_state) not in {("draft", "publishing"), ("publishing", "live"), ("publishing", "draft")}:
            raise ValueError("Invalid publication transition")
        with self._transaction(write=True) as db:
            game = self._game(db, game_id, owner_id)
            self._owner(game, owner_id)
            if game.state != "open" or game.group_id is None:
                return False
            if (previous, next_state) == ("publishing", "draft") and game.member_count > 1:
                return False
            return db.execute("""UPDATE games SET publication=? WHERE id=? AND publication=?""",
                              (next_state, game_id, previous)).rowcount == 1

    def peek_invite(self, invite_token: str) -> Game:
        """Show only the exchange summary; no names, account IDs or reusable token."""
        if not isinstance(invite_token, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{22}", invite_token):
            raise StoreError("not_found")
        with self._transaction() as db:
            row = db.execute(
                """SELECT g.id,g.title,0 AS owner_id,g.state,'' AS invite_token,g.draw_at,g.group_id,
                   (SELECT count(*) FROM members WHERE game_id=g.id) AS member_count
                   FROM games g WHERE g.invite_token=? AND g.publication <> 'draft'""", (invite_token,),
            ).fetchone()
            if row is None:
                raise StoreError("not_found")
            return Game(**dict(row))

    def join_game(self, invite_token: str, user_id: int, display_name: str) -> Game:
        _identifier(user_id)
        if not isinstance(invite_token, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{22}", invite_token):
            raise StoreError("not_found")
        with self._transaction(write=True) as db:
            game = db.execute("SELECT id,state,draw_at FROM games WHERE invite_token=? AND publication <> 'draft'",
                              (invite_token,)).fetchone()
            if game is None:
                raise StoreError("not_found")
            gid = game["id"]
            if not db.execute("SELECT 1 FROM members WHERE game_id=? AND user_id=?",
                              (gid, user_id)).fetchone():
                if game["state"] != "open" or (game["draw_at"] is not None and game["draw_at"] <= int(time.time())):
                    raise StoreError("game_closed")
                total = db.execute("SELECT count(*) FROM members WHERE game_id=?", (gid,)).fetchone()[0]
                if total >= MAX_CONSTRAINED and db.execute("SELECT 1 FROM exclusions WHERE game_id=? LIMIT 1", (gid,)).fetchone():
                    raise StoreError("exclusions_limit")
                if total >= MAX_MEMBERS:
                    raise StoreError("game_full")
                display_name = _text(display_name, MAX_NAME)
                # Compare in Python: SQLite NOCASE alone only handles ASCII.
                canonical = unicodedata.normalize("NFKC", display_name).casefold()
                names = db.execute("SELECT display_name FROM members WHERE game_id=?", (gid,))
                if any(unicodedata.normalize("NFKC", r[0]).casefold() == canonical for r in names):
                    raise StoreError("name_taken")
                db.execute("INSERT INTO members(game_id,user_id,display_name) VALUES(?,?,?)",
                           (gid, user_id, display_name))
            return self._game(db, gid, user_id)

    def list_games(self, user_id: int) -> list[Game]:
        with self._transaction() as db:
            rows = db.execute(self._VISIBLE_GAMES_SQL + " ORDER BY m.game_id DESC",
                              (_identifier(user_id),))
            return [self._summary(row) for row in rows]

    def has_memberships(self, user_id: int) -> bool:
        with self._transaction() as db:
            return db.execute("SELECT 1 FROM members WHERE user_id=? LIMIT 1",
                              (_identifier(user_id),)).fetchone() is not None

    def list_games_page(self, user_id: int, *, limit: int, offset: int = 0,
                        drawn_only: bool = False) -> list[Game]:
        """Only materialize the requested slice; controls may request one look-ahead row."""
        _identifier(limit)
        _identifier(offset, zero=True)
        if limit > 100 or type(drawn_only) is not bool:
            raise StoreError("invalid_input")
        with self._transaction() as db:
            sql = self._VISIBLE_GAMES_SQL + (" AND g.state='drawn'" if drawn_only else "")
            rows = db.execute(sql + " ORDER BY m.game_id DESC LIMIT ? OFFSET ?",
                              (_identifier(user_id), limit, offset))
            return [self._summary(row) for row in rows]

    def get_game(self, game_id: int, user_id: int) -> Game:
        with self._transaction() as db:
            return self._game(db, game_id, user_id)

    def list_members(self, game_id: int, user_id: int) -> list[Member]:
        with self._transaction() as db:
            self._owner(self._game(db, game_id, user_id), user_id)
            rows = db.execute("SELECT user_id,display_name FROM members WHERE game_id=? ORDER BY rowid",
                              (game_id,))
            return [Member(**dict(row)) for row in rows]

    def list_wish_statuses(self, game_id: int, owner_id: int) -> list[tuple[str, bool]]:
        """Organizer-only roster; never return wishes or assignment details."""
        with self._transaction() as db:
            self._owner(self._game(db, game_id, owner_id), owner_id)
            rows = db.execute("""SELECT display_name, (wish <> '' OR avoid <> '') AS filled
                              FROM members WHERE game_id=? ORDER BY rowid""", (game_id,))
            return [(row["display_name"], bool(row["filled"])) for row in rows]

    def _get_note(self, game_id: int, user_id: int, column: str) -> str:
        if column not in ("wish", "avoid"):
            raise ValueError("Invalid note column")
        with self._transaction() as db:
            self._game(db, game_id, user_id)
            return db.execute(f"SELECT {column} FROM members WHERE game_id=? AND user_id=?",
                              (game_id, user_id)).fetchone()[0]

    def _set_note(self, game_id: int, user_id: int, column: str, value: str) -> bool:
        if column not in ("wish", "avoid"):
            raise ValueError("Invalid note column")
        value = _text(value, MAX_WISH, multiline=True)
        with self._transaction(write=True) as db:
            game = self._game(db, game_id, user_id)
            previous, other = db.execute(
                f"SELECT {column}, {'avoid' if column == 'wish' else 'wish'} FROM members "
                "WHERE game_id=? AND user_id=?", (game_id, user_id)).fetchone()
            if value == previous:
                return False
            db.execute(f"UPDATE members SET {column}=? WHERE game_id=? AND user_id=?",
                       (value, game_id, user_id))
            if game.state == "drawn":
                # Resolve the giver in this transaction, never from a callback. Coalesce
                # edits without copying text, resetting a lease or bypassing retry_after.
                queued = db.execute("""INSERT INTO wish_notices(game_id,giver,field,was_filled,filled)
                    SELECT game_id,giver,?,?,? FROM assignments WHERE game_id=? AND recipient=?
                    ON CONFLICT(game_id,giver,field) DO UPDATE SET
                        filled=excluded.filled,revision=revision+1,attempt=0""",
                    (column, bool(previous), bool(value), game_id, user_id))
                if not queued.rowcount:
                    raise StoreError("not_found")
            elif game.group_id is not None and bool(previous or other) != bool(value or other):
                db.execute("""INSERT OR IGNORE INTO owner_card_refresh
                           SELECT game_id,0 FROM owner_cards WHERE game_id=?""", (game_id,))
            return True

    def get_preferences(self, game_id: int, user_id: int) -> tuple[str, str]:
        """Read both personal fields from the caller's own membership row."""
        with self._transaction() as db:
            row = db.execute("SELECT wish,avoid FROM members WHERE game_id=? AND user_id=?",
                             (_identifier(game_id), _identifier(user_id))).fetchone()
            if row is None:
                raise StoreError("not_found")
            return row[0], row[1]

    def get_wish(self, game_id: int, user_id: int) -> str:
        return self._get_note(game_id, user_id, "wish")

    def get_avoid(self, game_id: int, user_id: int) -> str:
        return self._get_note(game_id, user_id, "avoid")

    def set_wish(self, game_id: int, user_id: int, wish: str) -> bool:
        return self._set_note(game_id, user_id, "wish", wish)

    def set_avoid(self, game_id: int, user_id: int, avoid: str) -> bool:
        return self._set_note(game_id, user_id, "avoid", avoid)

    def clear_wish(self, game_id: int, user_id: int) -> bool:
        return self.set_wish(game_id, user_id, "")

    def clear_avoid(self, game_id: int, user_id: int) -> bool:
        return self.set_avoid(game_id, user_id, "")

    def _commit_draw(self, db: sqlite3.Connection, game_id: int) -> bool:
        members = [r[0] for r in db.execute("SELECT user_id FROM members WHERE game_id=?", (game_id,))]
        if len(members) < MIN_MEMBERS:
            raise StoreError("too_few")
        try:
            pairs = make_assignments(members, self._blocked_pairs(db, game_id))
        except ImpossibleDraw:
            raise StoreError("impossible_draw") from None
        if set(pairs) != set(members) or set(pairs.values()) != set(members) or any(g == r for g, r in pairs.items()):
            raise RuntimeError("Invalid draw; transaction rolled back")
        db.executemany("INSERT INTO assignments(game_id,giver,recipient) VALUES(?,?,?)",
                       ((game_id, giver, recipient) for giver, recipient in pairs.items()))
        # Rows contain no wish, recipient name, or message body. Delivery is only
        # claimed for a positive user ID that opened a private conversation.
        db.execute("INSERT INTO deliveries(game_id,giver) SELECT game_id,giver FROM assignments WHERE game_id=?",
                   (game_id,))
        db.execute("""UPDATE games SET state='drawn',drawn_at=CURRENT_TIMESTAMP,
                      draw_at=NULL,schedule_failed=0,schedule_failure_reason=NULL WHERE id=?""", (game_id,))
        return True

    def draw_game(self, game_id: int, user_id: int, *, confirmed_members: tuple[int, ...] | None = None) -> bool:
        with self._transaction(write=True) as db:
            game = self._game(db, game_id, user_id)
            self._owner(game, user_id)
            if game.state == "drawn":
                return False
            if game.publication != "live":
                raise StoreError("draft_unpublished")
            if confirmed_members is not None:
                current = tuple(r[0] for r in db.execute(
                    "SELECT user_id FROM members WHERE game_id=? ORDER BY user_id", (game_id,)))
                if current != confirmed_members:
                    raise StoreError("roster_changed")
            return self._commit_draw(db, game_id)

    @staticmethod
    def _require_open(game: Game) -> None:
        # Called inside the same write transaction as the change. The scheduler
        # may not have picked up a due game yet.
        if game.state != "open":
            raise StoreError("game_closed")
        if game.draw_at is not None and game.draw_at <= int(time.time()):
            raise StoreError("draw_due")

    def set_draw_at(self, game_id: int, user_id: int, draw_at: int | None) -> None:
        """Set a UTC epoch deadline, or cancel with None. Never draws as a side effect."""
        with self._transaction(write=True) as db:
            game = self._game(db, game_id, user_id)
            self._owner(game, user_id)
            self._require_open(game)
            if game.publication != "live":
                raise StoreError("draft_unpublished")
            if draw_at is not None and (
                _identifier(draw_at) <= int(time.time()) or draw_at > 253402300799
            ):
                raise StoreError("invalid_input")
            db.execute("UPDATE games SET draw_at=?,schedule_failed=0,schedule_failure_reason=NULL WHERE id=?", (draw_at, game_id))

    def run_due_draws(self, now: int) -> int:
        """Claim each deadline under the same lock as manual draws; safe on retry/restart."""
        _identifier(now, zero=True)
        with self._transaction() as db:
            due = [r[0] for r in db.execute(
                "SELECT id FROM games WHERE state='open' AND publication='live' AND draw_at<=? ORDER BY draw_at,id LIMIT 128", (now,)
            )]
        finished = 0
        for game_id in due:
            with self._transaction(write=True) as db:
                if not db.execute("SELECT 1 FROM games WHERE id=? AND state='open' AND publication='live' AND draw_at<=?",
                                  (game_id, now)).fetchone():
                    continue
                try:
                    self._commit_draw(db, game_id)
                except StoreError as exc:
                    if exc.code not in ("too_few","impossible_draw"):
                        raise
                    db.execute("UPDATE games SET draw_at=NULL,schedule_failed=1,schedule_failure_reason=? WHERE id=?", (exc.code, game_id))
                else:
                    finished += 1
        return finished

    def my_gift(self, game_id: int, user_id: int) -> Gift:
        with self._transaction() as db:
            if self._game(db, game_id, user_id).state != "drawn":
                raise StoreError("not_drawn")
            row = db.execute(
                """SELECT m.display_name, m.wish, m.avoid FROM assignments a
                   JOIN members m ON m.game_id=a.game_id AND m.user_id=a.recipient
                   WHERE a.game_id=? AND a.giver=?""", (game_id, user_id),
            ).fetchone()
            if row is None:
                raise RuntimeError("Missing assignment for drawn game")
            return Gift(**dict(row))

    def mark_dm_ready(self, user_id: int) -> None:
        """The caller must validate a private update whose chat.id equals from.id."""
        with self._transaction(write=True) as db:
            db.execute("INSERT OR IGNORE INTO dm_ready(user_id) VALUES(?)", (_identifier(user_id),))

    # Consider a single ordered index head at a time; joining both state
    # ranges with OR and sorting them made each claim sort the entire backlog.
    # An expired lease previously belonged to a ready DM; keep the join anyway
    # so both paths require current readiness, with no membership disclosure.
    _EXPIRED_DELIVERY = """SELECT d.game_id,d.giver,d.attempt FROM deliveries d
        JOIN dm_ready r ON r.user_id=d.giver
        WHERE d.state='leased' AND d.lease_until<=?
        ORDER BY d.lease_until LIMIT 1"""
    _WAITING_DELIVERY = """SELECT d.game_id,d.giver,d.attempt FROM deliveries d
        JOIN dm_ready r ON r.user_id=d.giver
        WHERE d.state='waiting' AND d.next_at<=?
        ORDER BY d.next_at,d.game_id,d.giver LIMIT 1"""

    @staticmethod
    def _claim_notice(db: sqlite3.Connection, now: int) -> Delivery | None:
        # next_at doubles as the lease deadline. An add undone before dispatch
        # needs no notification, and a crashed last attempt must not loop forever.
        db.execute(f"DELETE FROM wish_notices WHERE next_at<=? AND ({_DISCARD_NOTICE})", (now,))
        # Never overtake a pending result. Legacy draws may have no result row.
        row = db.execute("""SELECT n.* FROM wish_notices n
            JOIN dm_ready r ON r.user_id=n.giver
            LEFT JOIN deliveries d ON d.game_id=n.game_id AND d.giver=n.giver
            WHERE n.next_at<=? AND (d.state IS NULL OR d.state IN ('sent','dead'))
            ORDER BY n.next_at,n.game_id,n.giver,n.field LIMIT 1""", (now,)).fetchone()
        if row is None:
            return None
        notice = WishNotice(row["field"], bool(row["was_filled"]), bool(row["filled"]), row["revision"])
        token = secrets.token_urlsafe(16)
        db.execute("""UPDATE wish_notices SET token=?,next_at=?,attempt=attempt+1
                      WHERE game_id=? AND giver=? AND field=?""",
                   (token, now+LEASE_SECONDS, row["game_id"], row["giver"], notice.field))
        return Delivery(row["game_id"], row["giver"], token, row["attempt"]+1, notice)

    @staticmethod
    def _finish_notice(db: sqlite3.Connection, delivery: Delivery, state: str, due: int) -> bool:
        notice = delivery.notice
        assert notice is not None
        key = (delivery.game_id, delivery.user_id, notice.field, delivery.claim_token)
        if state != "waiting":
            done = db.execute("""DELETE FROM wish_notices
                WHERE game_id=? AND giver=? AND field=? AND token=? AND revision=?""",
                (*key, notice.revision))
            if done.rowcount:
                return True
        # A newer edit during the send still needs a turn. Only an accepted
        # message changes what the giver has seen; a stale token cannot finish it.
        changed = db.execute("""UPDATE wish_notices SET token=NULL,next_at=?,
            was_filled=CASE WHEN ?='sent' THEN ? ELSE was_filled END
            WHERE game_id=? AND giver=? AND field=? AND token=?""",
            (due, state, notice.filled, *key))
        return bool(changed.rowcount)

    def claim_delivery(self, now: int) -> Delivery | None:
        """Atomically lease one unsent DM without exposing recipient data to the queue."""
        _identifier(now, zero=True)
        with self._transaction(write=True) as db:
            # Final attempt crashed or timed out: rely on manual private retrieval.
            db.execute("""UPDATE deliveries SET state='dead',token=NULL,lease_until=NULL
                          WHERE state='leased' AND lease_until<=? AND attempt>=?""", (now, DELIVERY_ATTEMPTS))
            row = db.execute(self._EXPIRED_DELIVERY, (now,)).fetchone()
            if row is None:
                row = db.execute(self._WAITING_DELIVERY, (now,)).fetchone()
            if row is None:
                return self._claim_notice(db, now)
            delivery = Delivery(row["game_id"], row["giver"], secrets.token_urlsafe(16), row["attempt"]+1)
            db.execute("""UPDATE deliveries SET state='leased',attempt=?,token=?,lease_until=?
                          WHERE game_id=? AND giver=?""",
                       (delivery.attempt, delivery.claim_token, now+LEASE_SECONDS, delivery.game_id, delivery.user_id))
            return delivery

    def finish_delivery(self, delivery: Delivery, outcome: str = "sent", retry_at: int | None = None) -> bool:
        """Only the current lease holder may finalize. A successful old acknowledgement is a no-op."""
        if outcome not in ("sent", "permanent", "retry"):
            raise StoreError("invalid_input")
        if retry_at is not None:
            _identifier(retry_at, zero=True)
        if outcome == "retry" and delivery.attempt < DELIVERY_ATTEMPTS:
            state = "waiting"
            due = retry_at if retry_at is not None else int(time.time()) + min(3600, 5*2**delivery.attempt)
        else:
            state = "sent" if outcome == "sent" else "dead"
            due = 0
        with self._transaction(write=True) as db:
            if delivery.notice is not None:
                if outcome == "retry" and retry_at is not None:
                    due = retry_at  # Also honor retry_after on a superseded final attempt.
                return self._finish_notice(db, delivery, state, due)
            row = db.execute("""UPDATE deliveries SET state=?,next_at=?,lease_until=NULL,token=NULL
                                WHERE game_id=? AND giver=? AND state='leased' AND token=? AND attempt=?""",
                             (state, due, delivery.game_id, delivery.user_id, delivery.claim_token, delivery.attempt))
            return row.rowcount == 1

    def leave_game(self, game_id: int, user_id: int) -> None:
        with self._transaction(write=True) as db:
            game = self._game(db, game_id, user_id)
            if game.owner_id == user_id:
                raise StoreError("owner_cannot_leave")
            self._require_open(game)
            db.execute("DELETE FROM members WHERE game_id=? AND user_id=?", (game_id, user_id))

    def delete_game(self, game_id: int, user_id: int) -> None:
        with self._transaction(write=True) as db:
            game = self._game(db, game_id, user_id)
            self._owner(game, user_id)
            if game.state == "open":
                self._require_open(game)
            db.execute("DELETE FROM games WHERE id=?", (game_id,))
