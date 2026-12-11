"""Private-game rules and owner-managed, bilateral gift exclusions."""

from dataclasses import dataclass
from datetime import date
import re
import sqlite3

from .draw import MAX_CONSTRAINED

MAX_BUDGET = 80
SETTINGS_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS game_rules (
        game_id INTEGER PRIMARY KEY REFERENCES games(id) ON DELETE CASCADE,
        budget TEXT NOT NULL DEFAULT '' CHECK(length(budget)<=80),
        exchange_date TEXT NOT NULL DEFAULT '' CHECK(length(exchange_date) IN (0,10))
    )""",
    """CREATE TABLE IF NOT EXISTS exclusions (
        game_id INTEGER NOT NULL,
        member_a INTEGER NOT NULL,
        member_b INTEGER NOT NULL,
        PRIMARY KEY(game_id,member_a,member_b),
        CHECK(member_a<member_b),
        FOREIGN KEY(game_id,member_a) REFERENCES members(game_id,user_id) ON DELETE CASCADE,
        FOREIGN KEY(game_id,member_b) REFERENCES members(game_id,user_id) ON DELETE CASCADE
    )""",
)


@dataclass(frozen=True)
class Rules:
    budget: str = ""
    exchange_date: str = ""  # local calendar date in ISO format, not a draw timer


def _exchange_date(text: str) -> str:
    from .store import StoreError

    if not isinstance(text, str) or len(text) > 40:
        raise StoreError("invalid_input")
    text = text.strip()
    if not text:
        return ""
    local = re.fullmatch(r"([0-9]{2})\.([0-9]{2})\.([0-9]{4})", text)
    if local:
        day, month, year = local.groups()
        text = f"{year}-{month}-{day}"
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", text):
        raise StoreError("invalid_input")
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError:
        raise StoreError("invalid_input") from None


class SettingsMixin:
    """Shares Store's transaction, authorization checks and SQLite connection.

    Method-local imports of StoreError/validators allow Store to inherit the
    mixin without moving the public exception used by callers and migrations.
    """

    @staticmethod
    def _rules(db: sqlite3.Connection, game_id: int) -> Rules:
        row = db.execute("SELECT budget,exchange_date FROM game_rules WHERE game_id=?",
                         (game_id,)).fetchone()
        return Rules(*row) if row is not None else Rules()

    def get_rules(self, game_id: int, user_id: int) -> Rules:
        with self._transaction() as db:
            self._game(db, game_id, user_id)
            return self._rules(db, game_id)

    def get_invite_rules(self, invite_token: str) -> Rules:
        """Only budget and date before membership, and only via an invite."""
        from .store import StoreError

        if not isinstance(invite_token, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{22}", invite_token):
            raise StoreError("not_found")
        with self._transaction() as db:
            row = db.execute("SELECT id FROM games WHERE invite_token=? AND state='open' AND publication <> 'draft'",
                             (invite_token,)).fetchone()
            if row is None:
                raise StoreError("not_found")
            return self._rules(db, row[0])

    def set_rules(self, game_id: int, user_id: int, *,
                  budget: str | None = None, exchange_date: str | None = None) -> Rules:
        """Update supplied fields only, atomically. An empty string clears a field."""
        from .store import StoreError, _text

        with self._transaction(write=True) as db:
            game = self._game(db, game_id, user_id)
            self._owner(game, user_id)
            if game.state != "open":
                raise StoreError("game_closed")
            current = self._rules(db, game_id)
            if budget is not None:
                if isinstance(budget, str) and not budget.strip():
                    budget = ""
                else:
                    budget = _text(budget, MAX_BUDGET)
            if exchange_date is not None:
                exchange_date = _exchange_date(exchange_date)
            updated = Rules(current.budget if budget is None else budget,
                            current.exchange_date if exchange_date is None else exchange_date)
            if updated != current:
                db.execute("""INSERT INTO game_rules(game_id,budget,exchange_date) VALUES(?,?,?)
                              ON CONFLICT(game_id) DO UPDATE SET
                              budget=excluded.budget,exchange_date=excluded.exchange_date""",
                           (game_id, updated.budget, updated.exchange_date))
            return updated

    @staticmethod
    def _exclusions(db: sqlite3.Connection, game_id: int) -> list[tuple[int, int]]:
        return [tuple(row) for row in db.execute(
            "SELECT member_a,member_b FROM exclusions WHERE game_id=? ORDER BY member_a,member_b",
            (game_id,))]

    @classmethod
    def _blocked_pairs(cls, db: sqlite3.Connection, game_id: int) -> tuple[tuple[int, int], ...]:
        """Used inside the same transaction that commits the draw."""
        return tuple(directed for a, b in cls._exclusions(db, game_id)
                     for directed in ((a, b), (b, a)))

    def list_exclusions(self, game_id: int, user_id: int) -> list[tuple[int, int]]:
        with self._transaction() as db:
            self._owner(self._game(db, game_id, user_id), user_id)
            return self._exclusions(db, game_id)

    def set_exclusion(self, game_id: int, user_id: int, member_a: int, member_b: int,
                      enabled: bool = True) -> None:
        """Idempotent; one row per unordered pair, scoped to this game."""
        from .store import StoreError, _identifier

        with self._transaction(write=True) as db:
            game = self._game(db, game_id, user_id)
            self._owner(game, user_id)
            if game.state != "open":
                raise StoreError("game_closed")
            a, b = sorted((_identifier(member_a), _identifier(member_b)))
            if a == b or type(enabled) is not bool:
                raise StoreError("invalid_input")
            if db.execute("SELECT count(*) FROM members WHERE game_id=? AND user_id IN (?,?)",
                          (game_id, a, b)).fetchone()[0] != 2:
                raise StoreError("not_found")
            if enabled:
                if game.member_count > MAX_CONSTRAINED:
                    raise StoreError("exclusions_limit")
                db.execute("""INSERT INTO exclusions(game_id,member_a,member_b) VALUES(?,?,?)
                              ON CONFLICT(game_id,member_a,member_b) DO NOTHING""",
                           (game_id, a, b))
            else:
                db.execute("DELETE FROM exclusions WHERE game_id=? AND member_a=? AND member_b=?",
                           (game_id, a, b))
