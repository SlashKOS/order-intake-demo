"""Order validation and creation."""

import hashlib
import json
import re
import unicodedata
import uuid

from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator

from . import db, outbox

CATALOG = {  # sku -> (title, price in kopecks)
    "MUG": ("Mug", 35000),
    "TSHIRT": ("T-shirt", 79900),
    "BAG": ("Tote bag", 45050),
}
CURRENCY = "UAH"
DUPLICATE_WINDOW = 600


class Conflict(Exception):
    pass


class Item(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sku: str
    qty: StrictInt = Field(ge=1, le=99)

    @field_validator("sku")
    @classmethod
    def known_sku(cls, value):
        if value not in CATALOG:
            raise ValueError("unknown sku")
        return value


class OrderIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    request_id: uuid.UUID
    name: str = Field(min_length=1, max_length=100)
    phone: str = Field(max_length=30)
    items: list[Item] = Field(min_length=1, max_length=20)

    @field_validator("name")
    @classmethod
    def printable_name(cls, value):
        if any(unicodedata.category(char) == "Cc" for char in value):
            raise ValueError("name has control characters")
        return value

    @field_validator("phone")
    @classmethod
    def normalise_phone(cls, value):
        if not re.fullmatch(r"\+?[0-9 ()\-]+", value):
            raise ValueError("phone has invalid characters")
        digits = re.sub(r"[^0-9]", "", value)
        if len(digits) == 10 and digits.startswith("0"):
            digits = "38" + digits
        if not re.fullmatch(r"380[0-9]{9}", digits):
            raise ValueError("not a Ukrainian phone number")
        return "+" + digits


def merged_items(order):
    """Same sku twice becomes one line; sorted, so equal carts look equal."""
    totals = {}
    for item in order.items:
        totals[item.sku] = totals.get(item.sku, 0) + item.qty
    return sorted(totals.items())


def _hash(*parts):
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()


def money(kopecks):
    return f"{kopecks // 100}.{kopecks % 100:02d}"


def create_order(path, order, now, sheets=False):
    """Returns (order row as dict, created: bool)."""
    items = merged_items(order)
    amount = sum(CATALOG[sku][1] * qty for sku, qty in items)
    body_hash = _hash(order.name, order.phone, items)
    fingerprint = _hash(order.phone, items)
    request_id = str(order.request_id)

    with db.transaction(path) as conn:
        existing = conn.execute("SELECT * FROM orders WHERE request_id = ?", (request_id,)).fetchone()
        if existing:
            if existing["body_hash"] != body_hash:
                raise Conflict("request_id was already used for another order")
            return dict(existing), False

        twin = conn.execute(
            "SELECT id FROM orders WHERE fingerprint = ? AND created_at >= ? "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (fingerprint, now - DUPLICATE_WINDOW),
        ).fetchone()
        order_id = str(uuid.uuid4())
        conn.execute(
            "INSERT INTO orders VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'new', ?)",
            (
                order_id,
                request_id,
                body_hash,
                fingerprint,
                twin["id"] if twin else None,
                order.name,
                order.phone,
                json.dumps(items),
                amount,
                CURRENCY,
                now,
            ),
        )
        # No name or phone in the message: staff opens the order list for details.
        text = f"New order {order_id[:8]}: {money(amount)} {CURRENCY}, {len(items)} item(s)"
        if twin:
            text += f". Possible duplicate of {twin['id'][:8]}"
        outbox.enqueue(conn, f"order:{order_id}:created", text, now)
        if sheets:  # the Sheets sender reads the order itself, so the message is just the id
            outbox.enqueue(conn, f"order:{order_id}:created:sheets", order_id, now, channel="sheets")
        row = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
        return dict(row), True
