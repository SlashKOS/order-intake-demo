"""Payment callback: signature check, idempotency, state change."""

import hashlib
import hmac
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt

from . import db, outbox
from .orders import Conflict, money

TOLERANCE = 300


class BadSignature(Exception):
    pass


class UnknownOrder(Exception):
    pass


class Event(BaseModel):
    model_config = ConfigDict(extra="forbid")
    event_id: str = Field(min_length=1, max_length=100)
    order_id: str = Field(min_length=1, max_length=100)
    status: Literal["success", "failed"]
    amount: StrictInt = Field(ge=0)
    currency: str = Field(min_length=3, max_length=3)


def sign(secret, timestamp, body):
    return hmac.new(secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()


def verify(secret, timestamp, signature, body, now):
    # Plain ASCII digits only: int() alone would also accept "1_000" or other scripts.
    if not (timestamp.isascii() and timestamp.isdigit() and len(timestamp) <= 12):
        raise BadSignature
    expected = sign(secret, timestamp, body)
    if not hmac.compare_digest(expected.encode(), signature.encode()):
        raise BadSignature
    if abs(now - int(timestamp)) > TOLERANCE:
        raise BadSignature


def process(path, event, body, now, sheets=False):
    """Apply one authentic event. Returns the result stored for it."""
    body_hash = hashlib.sha256(body).hexdigest()
    with db.transaction(path) as conn:
        seen = conn.execute("SELECT * FROM events WHERE event_id = ?", (event.event_id,)).fetchone()
        if seen:
            if seen["body_hash"] != body_hash:
                raise Conflict("event_id was already used with another body")
            return seen["result"]

        order = conn.execute("SELECT * FROM orders WHERE id = ?", (event.order_id,)).fetchone()
        if not order:
            raise UnknownOrder

        result = decide(order, event)
        conn.execute(
            "INSERT INTO events VALUES (?, ?, ?, ?, ?)",
            (event.event_id, order["id"], body_hash, result, now),
        )
        short = order["id"][:8]
        if result in ("paid", "failed"):
            conn.execute("UPDATE orders SET status = ? WHERE id = ?", (result, order["id"]))
            text = f"Order {short}: payment {result}, {money(order['amount'])} {order['currency']}"
            outbox.enqueue(conn, f"order:{order['id']}:{result}", text, now)
            if sheets:
                outbox.enqueue(
                    conn, f"order:{order['id']}:{result}:sheets", order["id"], now, channel="sheets"
                )
        elif result == "rejected":
            text = f"ALERT order {short}: payment amount or currency does not match the order"
            outbox.enqueue(conn, f"event:{event.event_id}:alert", text, now)
        elif result == "needs_review":
            text = f"ALERT order {short}: second successful payment, possible double charge"
            outbox.enqueue(conn, f"event:{event.event_id}:alert", text, now)
        return result


def decide(order, event):
    # A decline moves no money, so its amount does not matter.
    same_money = (event.amount, event.currency) == (order["amount"], order["currency"])
    if event.status == "success" and not same_money:
        return "rejected"
    if order["status"] == "paid":
        return "needs_review" if event.status == "success" else "ignored"
    return "paid" if event.status == "success" else "failed"
