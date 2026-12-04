import json
from urllib.parse import parse_qs

import httpx
import jwt
import pytest
from conftest import Shop
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from order_intake import db, outbox, sheets
from order_intake.config import ConfigError, Settings

SHEET_ID = "sheet-123"
EMAIL = "demo-bot@demo-project.iam.gserviceaccount.com"


@pytest.fixture(scope="module")
def key_pem():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()


class FakeGoogle:
    """Token endpoint + Sheets values.get/values.update over an in-memory grid."""

    def __init__(self, key_pem, rows=None):
        self.public_key = serialization.load_pem_private_key(key_pem.encode(), None).public_key()
        self.rows = [list(r) for r in (rows or [])]
        self.token_calls = 0
        self.input_options = []
        self.insert_options = []
        self.fail = []  # status codes returned by the next Sheets calls

    def handle(self, request):
        if request.url.host == "oauth2.googleapis.com":
            self.token_calls += 1
            form = parse_qs(request.content.decode())
            claims = jwt.decode(
                form["assertion"][0],
                self.public_key,
                algorithms=["RS256"],
                audience="https://oauth2.googleapis.com/token",
                options={"verify_iat": False, "verify_exp": False},  # the test clock is not the real clock
            )
            assert claims["exp"] - claims["iat"] == 3600
            assert claims["iss"] == EMAIL
            assert claims["scope"] == "https://www.googleapis.com/auth/spreadsheets"
            return httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})
        assert request.headers["Authorization"] == "Bearer tok"
        if self.fail:
            return httpx.Response(self.fail.pop(0))
        prefix = f"/v4/spreadsheets/{SHEET_ID}/values/"
        assert request.url.path.startswith(prefix)
        cell_range = request.url.path[len(prefix) :]
        if request.method == "GET":
            assert cell_range == "'Orders'!A:A"
            column = [[r[0]] if r and r[0] else [] for r in self.rows]
            while column and not column[-1]:
                column.pop()
            return httpx.Response(200, json={"values": column} if column else {})
        self.input_options.append(request.url.params["valueInputOption"])
        values = json.loads(request.content)["values"]
        if request.method == "POST":
            # values.append: new rows go under the last row that has any value.
            assert cell_range == "'Orders'!A:G:append"
            self.insert_options.append(request.url.params["insertDataOption"])
            while self.rows and not any(self.rows[-1]):
                self.rows.pop()
            self.rows.extend(values)
            return httpx.Response(200, json={})
        assert request.method == "PUT"
        start = int(cell_range.split("!A")[1].split(":")[0])
        for offset, row_values in enumerate(values):
            index = start - 1 + offset
            while len(self.rows) <= index:
                self.rows.append([])
            self.rows[index] = row_values
        return httpx.Response(200, json={})

    def client(self):
        return httpx.Client(transport=httpx.MockTransport(self.handle), timeout=10)


def account(key_pem, client, clock=lambda: 1_800_000_000):
    info = {"client_email": EMAIL, "private_key": key_pem, "token_uri": "https://oauth2.googleapis.com/token"}
    return sheets.ServiceAccount(info, client, clock)


@pytest.fixture
def sheet_shop(tmp_path, key_pem):
    shop = Shop(str(tmp_path / "s.db"))
    google = FakeGoogle(key_pem)
    client = google.client()
    settings = Settings(shop.path, "test-password", "test-secret", sheets_spreadsheet_id=SHEET_ID)
    from order_intake.app import create_app

    telegram = []
    senders = {
        "telegram": telegram.append,
        "sheets": sheets.sheets_sender(shop.path, SHEET_ID, account(key_pem, client), client),
    }
    shop.app = create_app(settings, clock=lambda: shop.time, sender=senders, run_worker=False)
    shop.google, shop.telegram, shop.senders = google, telegram, senders
    with TestClient(shop.app) as test_client:
        shop.client = test_client
        yield shop


def deliver(shop):
    outbox.deliver_due(shop.path, shop.senders, lambda: shop.time)


# 1
def test_order_enqueues_telegram_and_sheets_together(sheet_shop):
    order = sheet_shop.order().json()
    rows = sheet_shop.sql("SELECT channel, dedupe_key, text FROM outbox ORDER BY id")
    assert [(r[0], r[1]) for r in rows] == [
        ("telegram", f"order:{order['order_id']}:created"),
        ("sheets", f"order:{order['order_id']}:created:sheets"),
    ]
    assert rows[1][2] == order["order_id"]
    deliver(sheet_shop)
    assert "Test Buyer" not in sheet_shop.telegram[0] and "+380670000000" not in sheet_shop.telegram[0]


def test_without_sheets_settings_only_telegram_is_enqueued(shop):
    shop.order()
    assert shop.sql("SELECT channel FROM outbox") == [("telegram",)]


# 2
def test_created_then_paid_gives_one_row_with_paid(sheet_shop):
    order = sheet_shop.order().json()
    sheet_shop.send(sheet_shop.event(order))
    keys = sheet_shop.sql("SELECT dedupe_key FROM outbox WHERE channel = 'sheets' ORDER BY id")
    assert keys == [
        (f"order:{order['order_id']}:created:sheets",),
        (f"order:{order['order_id']}:paid:sheets",),
    ]
    deliver(sheet_shop)
    data = [r for r in sheet_shop.google.rows[1:] if r]
    assert len(data) == 1 and data[0][0] == order["order_id"] and data[0][6] == "paid"


def test_same_message_twice_keeps_one_row(sheet_shop):
    order = sheet_shop.order().json()
    send = sheet_shop.senders["sheets"]
    send(order["order_id"])
    send(order["order_id"])
    assert [r[0] for r in sheet_shop.google.rows] == ["order_id", order["order_id"]]


def test_late_created_message_does_not_bring_back_old_status(sheet_shop):
    order = sheet_shop.order().json()
    sheet_shop.send(sheet_shop.event(order))
    send = sheet_shop.senders["sheets"]
    send(order["order_id"])  # the "paid" delivery
    send(order["order_id"])  # a late repeat of "created"
    assert sheet_shop.google.rows[1][6] == "paid"


# 3
def test_empty_sheet_gets_header_and_full_row(sheet_shop):
    order = sheet_shop.order(items=[{"sku": "MUG", "qty": 2}]).json()
    sheet_shop.senders["sheets"](order["order_id"])
    header, row = sheet_shop.google.rows
    assert header == list(sheets.HEADER)
    assert header == ["order_id", "created_utc", "name", "phone", "items", "total_uah", "status"]
    assert row[0] == order["order_id"]
    assert row[1] == "2027-01-15 08:00:00"
    assert row[2:5] == ["Test Buyer", "+380670000000", "MUG x2"]
    assert row[5] == f"{order['amount'] // 100}.{order['amount'] % 100:02d}"
    assert row[6] == "new"


@pytest.mark.parametrize("position", [2, 5])
def test_existing_row_is_updated_in_place(sheet_shop, position):
    order = sheet_shop.order().json()
    google = sheet_shop.google
    google.rows = [list(sheets.HEADER)] + [[f"other-{i}"] for i in range(2, 7)]
    google.rows[position - 1] = [order["order_id"], "old", "", "", "", "", "stale"]
    sheet_shop.senders["sheets"](order["order_id"])
    assert len(google.rows) == 6
    assert google.rows[position - 1][0] == order["order_id"] and google.rows[position - 1][6] == "new"
    assert all(r[0].startswith("other-") for i, r in enumerate(google.rows[1:], 2) if i != position)


def test_duplicate_id_in_sheet_updates_the_first(sheet_shop):
    order = sheet_shop.order().json()
    google = sheet_shop.google
    google.rows = [list(sheets.HEADER), [order["order_id"], "a"], ["x"], [order["order_id"], "b"]]
    sheet_shop.senders["sheets"](order["order_id"])
    assert google.rows[1][6] == "new" and google.rows[3] == [order["order_id"], "b"]


def test_new_order_goes_below_the_last_used_row(sheet_shop):
    order = sheet_shop.order().json()
    google = sheet_shop.google
    google.rows = [list(sheets.HEADER), ["a"], [], ["b"]]
    sheet_shop.senders["sheets"](order["order_id"])
    assert google.rows[4][0] == order["order_id"] and google.rows[1:4] == [["a"], [], ["b"]]


# 4
def test_values_are_written_raw_and_unchanged(sheet_shop):
    order = sheet_shop.order(name='=HYPERLINK("x")').json()
    sheet_shop.senders["sheets"](order["order_id"])
    assert sheet_shop.google.rows[1][2] == '=HYPERLINK("x")'
    assert sheet_shop.google.rows[1][3] == "+380670000000"
    assert set(sheet_shop.google.input_options) == {"RAW"}
    assert sheet_shop.google.insert_options == ["INSERT_ROWS"]


def test_new_row_never_overwrites_notes_in_other_columns(sheet_shop):
    order = sheet_shop.order().json()
    google = sheet_shop.google
    google.rows = [list(sheets.HEADER), ["a"], ["", "staff note"]]
    sheet_shop.senders["sheets"](order["order_id"])
    assert google.rows[2] == ["", "staff note"] and google.rows[3][0] == order["order_id"]


def test_header_comes_back_when_row_one_is_empty(sheet_shop):
    order = sheet_shop.order().json()
    google = sheet_shop.google
    google.rows = [[], ["a"]]
    sheet_shop.senders["sheets"](order["order_id"])
    assert google.rows[0] == list(sheets.HEADER) and google.rows[1] == ["a"]
    assert google.rows[2][0] == order["order_id"]


# 5
def test_sheets_outage_kills_only_the_sheets_message(sheet_shop):
    order = sheet_shop.order().json()
    sheet_shop.google.fail = [503] * outbox.MAX_ATTEMPTS
    for _ in range(outbox.MAX_ATTEMPTS + 1):
        deliver(sheet_shop)
        sheet_shop.time += outbox.RETRY_SECONDS
    assert sheet_shop.sql("SELECT channel, status FROM outbox ORDER BY id") == [
        ("telegram", "sent"),
        ("sheets", "dead"),
    ]
    page = sheet_shop.client.get("/admin", auth=("admin", "test-password")).text
    assert "<td>sheets</td>" in page and "<td>dead</td>" in page and order["order_id"] in page


def test_errors_carry_only_the_status(sheet_shop):
    order = sheet_shop.order().json()
    sheet_shop.google.fail = [403]
    with pytest.raises(outbox.SendError) as error:
        sheet_shop.senders["sheets"](order["order_id"])
    assert str(error.value) == "sheets HTTP 403"


def test_network_error_is_a_send_error(key_pem, sheet_shop):
    def down(request):
        raise httpx.ConnectError("no route")

    client = httpx.Client(transport=httpx.MockTransport(down))
    send = sheets.sheets_sender(sheet_shop.path, SHEET_ID, account(key_pem, client), client)
    order = sheet_shop.order().json()
    with pytest.raises(outbox.SendError, match="ConnectError"):
        send(order["order_id"])


def test_token_is_cached_until_it_expires(key_pem):
    google = FakeGoogle(key_pem)
    now = [1_800_000_000]
    acc = account(key_pem, google.client(), clock=lambda: now[0])
    acc.token()
    acc.token()
    assert google.token_calls == 1
    now[0] += 3600 - 61
    acc.token()
    assert google.token_calls == 1
    now[0] += 1  # 60 s before expiry: refreshed early
    acc.token()
    assert google.token_calls == 2


def test_401_drops_the_cached_token(sheet_shop):
    order = sheet_shop.order().json()
    google = sheet_shop.google
    send = sheet_shop.senders["sheets"]
    send(order["order_id"])
    assert google.token_calls == 1
    google.fail = [401]
    with pytest.raises(outbox.SendError, match="sheets HTTP 401"):
        send(order["order_id"])
    send(order["order_id"])
    assert google.token_calls == 2


def test_message_for_channel_without_sender_retries_then_dies(shop):
    with db.transaction(shop.path) as conn:
        outbox.enqueue(conn, "k", "some-order", shop.time, channel="sheets")
    for _ in range(outbox.MAX_ATTEMPTS):
        outbox.deliver_due(shop.path, lambda text: None, lambda: shop.time)
        shop.time += outbox.RETRY_SECONDS
    assert shop.sql("SELECT status FROM outbox") == [("dead",)]


# 6
def test_old_database_gets_the_channel_column(tmp_path):
    path = str(tmp_path / "old.db")
    with db.connect(path) as conn:
        conn.executescript(
            db.SCHEMA.replace(
                "    channel TEXT NOT NULL DEFAULT 'telegram' CHECK (channel IN ('telegram', 'sheets')),\n",
                "",
            )
        )
        conn.execute("INSERT INTO outbox (dedupe_key, text, next_at) VALUES ('k', 'old', 1)")
    db.init(path)
    db.init(path)  # second start is a no-op
    with db.connect(path) as conn:
        assert [tuple(r) for r in conn.execute("SELECT channel, text FROM outbox")] == [("telegram", "old")]


def test_sheets_settings_come_in_pairs():
    base = {"ADMIN_PASSWORD": "x", "PAYMENT_SECRET": "s"}
    with pytest.raises(ConfigError):
        Settings.from_env(base | {"SHEETS_SPREADSHEET_ID": "id"})
    with pytest.raises(ConfigError):
        Settings.from_env(
            base | {"SHEETS_SPREADSHEET_ID": "id", "SHEETS_KEY_FILE": "k.json", "SHEETS_TAB": "My Tab"}
        )
    settings = Settings.from_env(base | {"SHEETS_SPREADSHEET_ID": "id", "SHEETS_KEY_FILE": "k.json"})
    assert settings.sheets_enabled and settings.sheets_tab == "Orders"
    assert not Settings.from_env(base).sheets_enabled


def test_demo_mode_ignores_sheets_settings():
    env = {
        "DEMO_MODE": "1",
        "ADMIN_PASSWORD": "x",
        "SHEETS_SPREADSHEET_ID": "id",
        "SHEETS_KEY_FILE": "k.json",
    }
    assert not Settings.from_env(env).sheets_enabled


def test_missing_key_file_stops_the_start(tmp_path):
    from order_intake.app import create_app

    settings = Settings(
        str(tmp_path / "x.db"),
        "p",
        "s",
        sheets_spreadsheet_id="id",
        sheets_key_file=str(tmp_path / "none.json"),
    )
    with pytest.raises(ConfigError, match="SHEETS_KEY_FILE"):
        create_app(settings)
