import csv
import io
import sqlite3
import time

import pytest
from fastapi.testclient import TestClient

from order_intake import db, outbox
from order_intake.app import create_app
from order_intake.config import ConfigError, Settings
from order_intake.pages import safe_cell

AUTH = ("admin", "test-password")


@pytest.mark.parametrize("url", ["/admin", "/admin/orders.csv"])
@pytest.mark.parametrize("auth", [None, ("admin", "wrong"), ("root", "test-password")])
def test_admin_needs_the_password(shop, url, auth):
    assert shop.client.get(url, auth=auth).status_code == 401


def test_admin_escapes_html(shop):
    shop.order(name="<script>alert(1)</script>")
    page = shop.client.get("/admin", auth=AUTH).text
    assert "<script>alert" not in page and "&lt;script&gt;" in page


def test_admin_shows_payments_to_check(shop):
    order = shop.order().json()
    shop.send(shop.event(order, amount=1))
    assert "<td>rejected</td>" in shop.client.get("/admin", auth=AUTH).text


def test_csv_is_guarded_against_formulas(shop):
    shop.order(name="=1+1")
    text = shop.client.get("/admin/orders.csv", auth=AUTH).text.lstrip("﻿")
    row = list(csv.DictReader(io.StringIO(text)))[0]
    assert row["name"] == "'=1+1"
    assert row["amount"] == "700.00"


@pytest.mark.parametrize("value", ["=1", "+1", "-1", "@x", "\t=1", " =1", "＝1"])
def test_safe_cell(value):
    assert safe_cell(value).startswith("'")


def test_mock_provider_does_not_exist_outside_demo(shop):
    order = shop.order().json()
    url = f"/mock-pay/{order['order_id']}"
    assert shop.client.get(url).status_code == 404
    assert shop.client.post(url, data={"action": "success"}).status_code == 404
    assert 'id="pay"' not in shop.client.get("/").text


@pytest.mark.parametrize(
    ("action", "answers", "status"),
    [
        ("success", ["paid"], "paid"),
        ("decline", ["failed"], "failed"),
        ("duplicate", ["paid"] * 2, "paid"),
        ("double_charge", ["paid", "needs_review"], "paid"),
        ("wrong_signature", ["401"], "new"),
        ("wrong_amount", ["rejected"], "new"),
    ],
)
def test_mock_provider_actions(demo_shop, action, answers, status):
    order = demo_shop.order().json()
    page = demo_shop.client.post(f"/mock-pay/{order['order_id']}", data={"action": action})
    assert page.status_code == 200
    for answer in answers:
        assert answer in page.text
    assert page.text.count("&quot;http&quot;") == len(answers)
    assert demo_shop.status(order) == status


def test_mock_unknown_action_and_order(demo_shop):
    order = demo_shop.order().json()
    url = f"/mock-pay/{order['order_id']}"
    assert demo_shop.client.get(url).status_code == 200
    assert demo_shop.client.post(url, data={"action": "x"}).status_code == 422
    assert demo_shop.client.get("/mock-pay/none").status_code == 404


def test_health_and_form(shop):
    assert shop.client.get("/health").json() == {"status": "ok"}
    assert "New order" in shop.client.get("/").text


def test_worker_delivers_in_the_background(tmp_path):
    sent = []
    settings = Settings(str(tmp_path / "w.db"), "p", "s")
    with TestClient(create_app(settings, sender=sent.append)) as client:
        client.post(
            "/orders",
            json={
                "request_id": "00000000-0000-4000-8000-000000000001",
                "name": "A",
                "phone": "0670000000",
                "items": [{"sku": "MUG", "qty": 1}],
            },
        )
        deadline = time.time() + 10
        while not sent and time.time() < deadline:
            time.sleep(0.1)
    assert len(sent) == 1


def test_app_refuses_to_start_without_secrets():
    for env in ({}, {"ADMIN_PASSWORD": "x"}, {"ADMIN_PASSWORD": "CHANGE_ME", "PAYMENT_SECRET": "x"}):
        with pytest.raises(ConfigError):
            Settings.from_env(env)


def test_demo_mode_ignores_real_secrets():
    env = {"DEMO_MODE": "1", "ADMIN_PASSWORD": "x", "PAYMENT_SECRET": "real", "TELEGRAM_TOKEN": "real"}
    settings = Settings.from_env(env | {"TELEGRAM_CHAT_ID": "1"})
    assert settings.payment_secret != "real"
    assert settings.telegram_token == "" and settings.telegram_chat_id == ""
    assert settings.payment_secret not in repr(settings)


@pytest.mark.parametrize(
    "extra",
    [
        {"ADMIN_PASSWORD": "пароль"},
        {"TELEGRAM_TOKEN": "t"},
        {"TELEGRAM_CHAT_ID": "1"},
        {"PAYMENT_SECRET": "  "},
    ],
)
def test_unsafe_settings_are_refused(extra):
    with pytest.raises(ConfigError):
        Settings.from_env({"ADMIN_PASSWORD": "x", "PAYMENT_SECRET": "y"} | extra)


def test_missing_telegram_is_reported(caplog):
    Settings.from_env({"ADMIN_PASSWORD": "x", "PAYMENT_SECRET": "y"})
    assert "Telegram is not configured" in caplog.text


def test_empty_db_path_means_the_default():
    env = {"DEMO_MODE": "1", "ADMIN_PASSWORD": "x", "DB_PATH": ""}
    assert Settings.from_env(env).db_path == "orders.db"


def test_demo_never_builds_a_telegram_sender(tmp_path, monkeypatch):
    def forbidden(*args):
        raise AssertionError("real sender in demo mode")

    monkeypatch.setattr(outbox, "telegram_sender", forbidden)
    create_app(Settings(str(tmp_path / "x.db"), "p", "s", True, "token", "1"))


def test_admin_shows_double_charge_and_waiting_messages(shop):
    order = shop.order().json()
    shop.send(shop.event(order))
    shop.send(shop.event(order))
    page = shop.client.get("/admin", auth=AUTH).text
    assert "<td>needs_review</td>" in page and "<td>pending</td>" in page


def test_worker_survives_an_error(tmp_path, monkeypatch):
    calls = []

    def flaky(*args):
        calls.append(1)
        raise RuntimeError

    monkeypatch.setattr(outbox, "deliver_due", flaky)
    monkeypatch.setattr("order_intake.app.POLL_SECONDS", 0.01)
    with TestClient(create_app(Settings(str(tmp_path / "w.db"), "p", "s"))):
        deadline = time.time() + 5
        while len(calls) < 3 and time.time() < deadline:
            time.sleep(0.02)
    assert len(calls) >= 3


def test_busy_database_gives_503(shop, monkeypatch):
    def locked(path):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(db, "transaction", locked)
    assert shop.order().status_code == 503


def test_database_settings(shop):
    with db.connect(shop.path) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
