"""Bounded in-memory update window; Telegram keeps the unacknowledged originals.

Only numeric completion receipts are persisted. Nothing here stores a Telegram
message, callback payload, wish, or an invitation on disk.
"""
from __future__ import annotations

from collections import OrderedDict
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait as wait_for
import logging
import time

from .telegram import ApiError, ConfigurationError, _retry

LOG = logging.getLogger(__name__)
WINDOW = 100
WORKERS = 6
SESSION_LIMIT = 2048


def _route(update):
    cb = update.get("callback_query")
    event = cb if isinstance(cb, dict) else update.get("message", update.get("my_chat_member", {}))
    event = event if isinstance(event, dict) else {}
    origin = cb.get("message") if isinstance(cb, dict) else event
    origin = origin if isinstance(origin, dict) else {}
    user, chat = event.get("from"), origin.get("chat")
    uid = user.get("id") if isinstance(user, dict) else None
    cid = chat.get("id") if isinstance(chat, dict) else None
    actor = uid if type(uid) is int else 0
    return actor, frozenset([("actor", actor)] + ([("chat", cid)] if type(cid) is int else []))


def _handle(app, update):
    started = time.monotonic()
    try:
        app.handle(update)
    except ApiError as exc:
        # A domain operation may already have committed. Never replay the whole
        # handler on a lost response. Definite 429s are retried by the transport
        # in this worker, preserving the original call and its return value.
        if exc.status in (401, 409):
            raise ConfigurationError("Проверьте токен и второй экземпляр бота.") from None
        LOG.warning("Ответ не подтверждён: Telegram %d; действие не повторяется.", exc.status)
    finally:
        took = time.monotonic() - started
        if took >= .35:
            kind = next((k for k in ("message", "callback_query", "my_chat_member") if k in update), "other")
            LOG.info("Update %s handler_ms=%d", kind, took * 1000)


def run(client, make_app, cursor, *, stopped, wait, halt):
    """Only acknowledge a completed prefix; serialize overlapping actor/chat keys.

    Window bounded by the maximum single Telegram page. If all six workers are
    busy, further updates wait; do not claim unconditional isolation or throughput.
    """
    records = OrderedDict()  # id -> (payload, actor, keys); incoming ID order
    sessions = OrderedDict()
    active = {}  # id -> future
    done = set(cursor.completed())
    last_cleanup = time.monotonic()
    backoff = 1
    executor = ThreadPoolExecutor(max_workers=WORKERS, thread_name_prefix="santa-input")
    last_fetch = 0.0
    offset = cursor.get()

    def harvest():
        for ident, future in list(active.items()):
            if not future.done():
                continue
            del active[ident]
            future.result()
            cursor.mark_complete(ident)
            done.add(ident)
        upto = None
        while records and (first := next(iter(records))) in done:
            records.popitem(last=False)
            done.discard(first)
            upto = first + 1
        if upto is not None:
            cursor.set(upto)
        return upto

    def start_ready():
        reserved = set()
        for ident, (_, _, keys) in records.items():
            if ident in active:
                reserved.update(keys)
        for ident, (update, actor, keys) in records.items():
            if len(active) >= WORKERS:
                break
            if ident in done or ident in active:
                continue
            if not reserved.intersection(keys):
                app = sessions.get(actor)
                if app is None:
                    app = sessions[actor] = make_app()
                sessions.move_to_end(actor)
                if len(sessions) > SESSION_LIMIT:
                    busy = {records[key][1] for key in active}
                    victim = next(key for key in sessions if key != actor and key not in busy)
                    del sessions[victim]
                active[ident] = executor.submit(_handle, app, update)
            # A waiting earlier job also owns its place in each actor/chat line.
            reserved.update(keys)

    try:
        while not stopped():
            prefix = harvest()
            if prefix is not None:
                offset = prefix
            elif not records:
                # Telegram may restart update numbering after a week of quiet.
                offset = cursor.get()
                if time.monotonic() - last_cleanup >= 3600:
                    done = set(cursor.completed())
                    last_cleanup = time.monotonic()
            start_ready()
            if records and active:
                # When a pending offset has already been returned, getUpdates
                # would immediately repeat that page. Avoid busy-looping while
                # still discovering unrelated arrivals during a long retry-after.
                delay = .5 - (time.monotonic() - last_fetch)
                if delay > 0 or len(records) >= WINDOW:
                    wait_for(list(active.values()), timeout=.5 if len(records) >= WINDOW else delay,
                             return_when=FIRST_COMPLETED)
                    continue
            try:
                updates = client.updates(offset)
                last_fetch = time.monotonic()
                backoff = 1
            except ApiError as exc:
                backoff, interrupted = _retry(exc, backoff, wait)
                if interrupted:
                    break
                continue
            for update in updates:
                ident = update.get("update_id") if isinstance(update, dict) else None
                if type(ident) is not int or ident < 0:
                    raise ConfigurationError("Получен некорректный update_id.")
                if (offset is not None and ident < offset) or ident in records:
                    continue
                if len(records) >= WINDOW:
                    break
                if records and ident < next(reversed(records)):
                    raise ConfigurationError("Нарушен порядок update_id; курсор не изменён.")
                actor, keys = _route(update)
                records[ident] = update, actor, keys
    finally:
        halt()
        executor.shutdown(wait=True, cancel_futures=False)
        # On orderly shutdown retain successful later receipts; interrupted
        # sends must not advance the cursor past their event.
        for ident, future in active.items():
            if not future.cancelled() and future.exception() is None:
                cursor.mark_complete(ident)
