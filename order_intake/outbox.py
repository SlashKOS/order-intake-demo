"""Notifications: stored with the change that caused them, delivered later by one worker."""

import logging

import httpx

from . import db

log = logging.getLogger(__name__)
MAX_ATTEMPTS = 5
RETRY_SECONDS = 30
BATCH = 20  # keeps a shutdown short when Telegram is slow


class SendError(Exception):
    pass


def enqueue(conn, dedupe_key, text, now, channel="telegram"):
    conn.execute(
        "INSERT INTO outbox (dedupe_key, channel, text, next_at) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(dedupe_key) DO NOTHING",
        (dedupe_key, channel, text, now),
    )


def dry_run_sender(text):
    print(f"[dry-run notification] {text}", flush=True)


def telegram_sender(token, chat_id):
    def send(text):
        try:
            response = httpx.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json={"chat_id": chat_id, "text": text},  # no parse_mode: plain text
                timeout=10,
            )
        except httpx.HTTPError as exc:
            # The URL holds the token, so only the error type is kept.
            raise SendError(type(exc).__name__) from None
        if response.status_code != 200:
            raise SendError(f"HTTP {response.status_code}")

    return send


def _no_sender(text):
    raise SendError("no sender for this channel")


def deliver_due(path, send, clock):
    """Send every due message once. The send happens outside any DB transaction.

    `send` is one function for Telegram, or a dict channel -> function.
    """
    senders = send if isinstance(send, dict) else {"telegram": send}
    with db.connect(path) as conn:
        rows = conn.execute(
            "SELECT id, channel, text, attempts FROM outbox WHERE status = 'pending' AND next_at <= ? ORDER BY next_at, id LIMIT ?",
            (int(clock()), BATCH),
        ).fetchall()
    for row in rows:
        attempts = row["attempts"] + 1
        try:
            senders.get(row["channel"], _no_sender)(row["text"])
            status = "sent"
        except Exception as exc:
            status = "dead" if attempts >= MAX_ATTEMPTS else "pending"
            detail = str(exc) if isinstance(exc, SendError) else type(exc).__name__
            log.warning(
                "outbox id=%s channel=%s attempt=%s status=%s error=%s",
                row["id"],
                row["channel"],
                attempts,
                status,
                detail,
            )
        with db.transaction(path) as conn:
            conn.execute(
                "UPDATE outbox SET status = ?, attempts = ?, next_at = ? WHERE id = ?",
                (status, attempts, int(clock()) + RETRY_SECONDS, row["id"]),
            )
