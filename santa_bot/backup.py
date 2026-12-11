"""Private, consistent SQLite backup; does not need a Telegram token."""
from __future__ import annotations

import argparse
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time


def backup_database(source: Path, destination: Path, *, timeout: float = 30.0) -> None:
    """Copy a live SQLite snapshot without replacing any destination file."""
    source = source.resolve(strict=True)
    if not source.is_file():
        raise ValueError("the database must be a regular file")
    destination = destination.absolute()
    if destination.exists() or destination.is_symlink():
        raise FileExistsError("choose a new backup name")
    deadline = time.monotonic() + timeout

    def progress(_status: int, _remaining: int, _total: int) -> None:
        if time.monotonic() > deadline:
            raise TimeoutError("backup timed out")

    # Stage in a private directory on the same filesystem. Only publish a
    # closed, verified single-file snapshot, with atomic no-overwrite semantics.
    with tempfile.TemporaryDirectory(prefix=".santa-backup-", dir=destination.parent) as stage:
        temp = Path(stage) / "snapshot.sqlite3"
        fd = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
        with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True, timeout=1)) as src:
            with closing(sqlite3.connect(temp, timeout=1)) as dst:
                src.execute("PRAGMA trusted_schema=OFF")
                dst.execute("PRAGMA trusted_schema=OFF")
                src.backup(dst, pages=128, progress=progress, sleep=0.1)
                if dst.execute("PRAGMA journal_mode=DELETE").fetchone()[0] != "delete":
                    raise sqlite3.DatabaseError("backup must be independent of journal files")
                dst.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
                if dst.execute("PRAGMA quick_check(1)").fetchone() != ("ok",):
                    raise sqlite3.DatabaseError("backup integrity check failed")
        # Windows FlushFileBuffers (via fsync) requires a writable handle.
        # Only the staged snapshot is reopened; the source remains read-only.
        with temp.open("r+b") as verify:
            os.fsync(verify.fileno())
        os.link(temp, destination)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Сохранить проверенную резервную копию SQLite.")
    parser.add_argument("destination", type=Path, help="имя нового файла в закрытой папке")
    parser.add_argument("--source", type=Path, default=Path(os.environ.get("SANTA_DB", "data/santa.sqlite3")))
    args = parser.parse_args(argv)
    try:
        backup_database(args.source, args.destination)
    except FileExistsError:
        print("Копия с таким именем уже существует. Выбери новое имя.", file=sys.stderr)
        return 2
    except (OSError, sqlite3.Error, ValueError):
        print("Копия не создана. Проверь исходную БД, доступ и файловую систему папки назначения.", file=sys.stderr)
        return 1
    print("Резервная копия SQLite создана и проверена.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
