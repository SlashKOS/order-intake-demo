import json
import uuid

import pytest
from fastapi.testclient import TestClient

from order_intake import db, payments
from order_intake.app import create_app
from order_intake.config import Settings

SECRET = "test-secret"


class Shop:
    """A running app with a controllable clock, plus short helpers."""

    def __init__(self, path, demo=False):
        self.time = 1_800_000_000
        self.path = path
        settings = Settings(path, "test-password", SECRET, demo_mode=demo)
        self.app = create_app(settings, clock=lambda: self.time, sender=lambda text: None, run_worker=False)

    def order(self, **changes):
        body = {
            "request_id": str(uuid.uuid4()),
            "name": "Test Buyer",
            "phone": "067 000 00 00",
            "items": [{"sku": "MUG", "qty": 2}],
        }
        return self.client.post("/orders", json=body | changes)

    def event(self, order, **changes):
        data = {
            "event_id": str(uuid.uuid4()),
            "order_id": order["order_id"],
            "status": "success",
            "amount": order["amount"],
            "currency": "UAH",
        }
        return json.dumps(data | changes).encode()

    def send(self, body, timestamp=None, signature=None):
        timestamp = str(self.time) if timestamp is None else timestamp
        signature = payments.sign(SECRET, timestamp, body) if signature is None else signature
        headers = {"X-Timestamp": timestamp, "X-Signature": signature}
        return self.client.post("/payments/callback", content=body, headers=headers)

    def sql(self, query, *args):
        with db.connect(self.path) as conn:
            return [tuple(row) for row in conn.execute(query, args).fetchall()]

    def status(self, order):
        return self.sql("SELECT status FROM orders WHERE id = ?", order["order_id"])[0][0]


def _shop(tmp_path, demo):
    shop = Shop(str(tmp_path / "t.db"), demo)
    with TestClient(shop.app) as client:
        shop.client = client
        yield shop


@pytest.fixture
def shop(tmp_path):
    yield from _shop(tmp_path, demo=False)


@pytest.fixture
def demo_shop(tmp_path):
    yield from _shop(tmp_path, demo=True)
