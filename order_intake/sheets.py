"""Google Sheets channel: one row per order, kept in step with the order in the database.

The outbox message holds only the order id. At delivery the sender reads the current order and
writes the whole row, so the delivery order and repeats do not matter: the sheet always ends at
the latest state, and a later event repairs a row after a dead message.
"""

import json
import time
from datetime import UTC, datetime
from urllib.parse import quote

import httpx
import jwt

from . import db
from .orders import money
from .outbox import SendError

SCOPE = "https://www.googleapis.com/auth/spreadsheets"
API = "https://sheets.googleapis.com/v4/spreadsheets"
HEADER = ("order_id", "created_utc", "name", "phone", "items", "total_uah", "status")
LAST_COLUMN = "G"  # matches len(HEADER)


def load_key(key_file):
    """Service-account key from Google Cloud: only the three fields we need are kept."""
    with open(key_file, encoding="utf-8") as f:
        data = json.load(f)
    return {k: data[k] for k in ("client_email", "private_key", "token_uri")}


class ServiceAccount:
    """OAuth2 access token from a signed JWT (Google's service-account flow), cached until expiry."""

    def __init__(self, info, client, clock=time.time):
        self.info, self.client, self.clock = info, client, clock
        self._token, self._expires = None, 0

    def reset(self):
        self._token, self._expires = None, 0

    def token(self):
        now = int(self.clock())
        if self._token and now < self._expires - 60:
            return self._token
        claims = {
            "iss": self.info["client_email"],
            "scope": SCOPE,
            "aud": self.info["token_uri"],
            "iat": now,
            "exp": now + 3600,
        }
        assertion = jwt.encode(claims, self.info["private_key"], algorithm="RS256")
        response = _call(
            self.client.post,
            self.info["token_uri"],
            data={"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": assertion},
            what="token",
        )
        body = response.json()
        self._token, self._expires = body["access_token"], now + int(body["expires_in"])
        return self._token


def _call(method, url, what="sheets", **kwargs):
    """HTTP call whose errors carry only the status or the error type: no URLs, bodies or personal data."""
    try:
        response = method(url, **kwargs)
    except httpx.HTTPError as exc:
        raise SendError(f"{what} {type(exc).__name__}") from None
    if response.status_code != 200:
        raise SendError(f"{what} HTTP {response.status_code}")
    return response


def row_for(order):
    created = datetime.fromtimestamp(order["created_at"], UTC).strftime("%Y-%m-%d %H:%M:%S")
    items = ", ".join(f"{sku} x{qty}" for sku, qty in json.loads(order["items"]))
    return [
        order["id"],
        created,
        order["name"],
        order["phone"],
        items,
        money(order["amount"]),
        order["status"],
    ]


def sheets_sender(path, spreadsheet_id, account, client, tab="Orders"):
    sheet = f"'{tab}'"  # quoted, so a tab named like a cell (ORD1) is still read as a tab

    def request(method, cell_range, **kwargs):
        url = f"{API}/{quote(spreadsheet_id, safe='')}/values/{quote(cell_range, safe='!:')}"
        headers = {"Authorization": f"Bearer {account.token()}"}
        try:
            return _call(getattr(client, method), url, headers=headers, **kwargs)
        except SendError as exc:
            if str(exc) == "sheets HTTP 401":
                account.reset()  # a revoked token is not reused on the next attempt
            raise

    # RAW everywhere: nothing is parsed, so "=..." stays text and "+380..." is not turned into a number.
    def update(row_number, row):
        cell_range = f"{sheet}!A{row_number}:{LAST_COLUMN}{row_number}"
        request("put", cell_range, params={"valueInputOption": "RAW"}, json={"values": [row]})

    def append(row):
        # INSERT_ROWS adds grid rows, so the sheet never runs out of rows and no cell is overwritten.
        params = {"valueInputOption": "RAW", "insertDataOption": "INSERT_ROWS"}
        request("post", f"{sheet}!A:{LAST_COLUMN}:append", params=params, json={"values": [row]})

    def send(order_id):
        with db.connect(path) as conn:
            order = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
        if order is None:
            raise SendError("order not found")
        row = row_for(order)
        column = request("get", f"{sheet}!A:A").json().get("values", [])
        if not column or not column[0]:
            update(1, list(HEADER))
        for number, cells in enumerate(column[1:], start=2):
            if cells and cells[0] == order_id:
                update(number, row)
                return
        append(row)

    return send
