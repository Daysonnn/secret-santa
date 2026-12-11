"""Start one long-poll worker: BOT_TOKEN=… SANTA_DB=data/santa.sqlite3 python -m santa_bot"""
from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import signal
import sqlite3
import sys
import threading
from contextlib import closing, contextmanager

from .telegram import ConfigurationError, Cursor, Shutdown, TelegramClient, bind_database_identity, identify
from .dispatch import run as dispatch_updates


@contextmanager
def single_worker_guard(path: Path):
    """Hold an OS-backed SQLite lock beside the DB; never write private data here.

    Do not unlink the sidecar on exit: another starter could be opening the same
    inode. Connection close/process exit releases the lock, including after a crash.
    """
    base = path.resolve()
    with closing(sqlite3.connect(base.with_name(base.name + ".worker-lock"), timeout=0)) as lock:
        try:
            lock.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError as error:
            if (getattr(error, "sqlite_errorcode", 0) & 255) in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
                raise ConfigurationError("Эту базу уже использует запущенный бот. Остановите его перед новым запуском.") from None
            raise
        yield


def clock_worker(make_store, make_app, stop, failed, *, interval=10, job="tick"):
    """Use this thread's own database handle; deadlines don't wait for Telegram."""
    try:
        with closing(make_store()) as clock_store:
            app = make_app(clock_store)
            work = getattr(app, job, None)
            if work is None and job in {"flush_deliveries", "sync_cards"}:
                return  # Offline/minimal adapters may not expose an outbox.
            if not callable(work):
                raise TypeError("В фоновом процессе отсутствует обработчик.")
            while not stop.is_set():
                next_delay = work()
                stop.wait(next_delay if job == "flush_deliveries" and type(next_delay) in (float, int)
                          else interval)
    except Exception as error:
        logging.error("Фоновый обработчик %s остановлен (%s).", job, type(error).__name__)
        failed.set()
        stop.set()


@contextmanager
def diagnostic_log(path: Path):
    root = logging.getLogger()
    try:
        log_file = RotatingFileHandler(path, maxBytes=512 * 1024, backupCount=2, encoding="utf-8")
    except OSError:
        logging.warning("Не удалось открыть журнал диагностики; вывод остаётся в консоли.")
        yield
        return
    log_file.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log_file.addFilter(lambda record: record.name == "root" or record.name.startswith("santa_bot."))
    root.addHandler(log_file)
    try:
        yield
    finally:
        root.removeHandler(log_file)
        log_file.close()


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    stop = threading.Event()
    # Protect newly created SQLite data/WAL/SHM files on Unix.
    os.umask(0o077)
    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, lambda *_: stop.set())
    try:
        client = TelegramClient(os.environ.get("BOT_TOKEN", ""), wait=stop.wait)
        path = Path(os.environ.get("SANTA_DB", "data/santa.sqlite3"))
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        profile = identify(client, stop.wait)
        if not profile:
            return 0
        with single_worker_guard(path), diagnostic_log(path.with_name("santa.log")):
            bind_database_identity(path, profile["id"])
            from .app import BotApp
            from .store import Store
            store = Store(str(path))
            try:
                failed = threading.Event()
                workers = [
                    threading.Thread(
                        target=clock_worker, name=job,
                        args=(lambda: Store(str(path)),
                              lambda db, job=job: BotApp(db, client, profile["username"],
                                  delivery_wait=stop.wait if job == "flush_deliveries" else None),
                              stop, failed),
                        kwargs={"interval": interval, "job": job},
                    )
                    for job, interval in (("tick", 10), ("flush_deliveries", 1), ("sync_cards", 1))
                ]
                with closing(Cursor(str(path), profile["id"])) as cursor:
                    started = []
                    try:
                        for worker in workers:
                            worker.start()
                            started.append(worker)
                        client.start_callback_worker(stop)
                        threading.Thread(
                            target=client.register_private_menu, args=(stop.is_set,),
                            name="telegram-command-menu", daemon=True,
                        ).start()
                        logging.info("Бот запущен. Для остановки нажмите Ctrl+C.")
                        dispatch_updates(client, lambda: BotApp(store, client, profile["username"]), cursor,
                                         stopped=stop.is_set, wait=stop.wait, halt=stop.set)
                    finally:
                        stop.set()
                        for worker in started:
                            worker.join()
                if failed.is_set():
                    return 1
            finally:
                close = getattr(store, "close", None)
                if close:
                    close()
            return 0
    except ConfigurationError as error:
        print(str(error), file=sys.stderr)
        return 2
    except (KeyboardInterrupt, Shutdown):
        return 0
    except Exception as error:
        # Exception messages from third-party/network/database layers may include
        # message bodies, URLs, token fragments, database paths or recipient names.
        logging.error("Бот остановлен (%s). Проверьте конфигурацию и доступ к БД.", type(error).__name__)
        return 1


if __name__ == "__main__":
    sys.exit(main())
