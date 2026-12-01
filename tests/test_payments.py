import hashlib
import hmac
import logging
from concurrent.futures import ThreadPoolExecutor

import pytest

from order_intake import outbox, payments


@pytest.fixture
def order(shop):
    return shop.order().json()


def test_success_marks_paid_and_notifies_once(shop, order):
    body = shop.event(order)
    for _ in range(3):
        response = shop.send(body)
        assert (response.status_code, response.json()) == (200, {"result": "paid"})
    assert shop.status(order) == "paid"
    key = f"order:{order['order_id']}:paid"
    assert shop.sql("SELECT count(*) FROM outbox WHERE dedupe_key = ?", key) == [(1,)]


def test_retry_two_hours_later_with_a_fresh_signature(shop, order):
    body = shop.event(order)
    shop.send(body)
    shop.time += 7200
    assert shop.send(body).json() == {"result": "paid"}


def test_old_signature_is_refused(shop, order):
    body, old = shop.event(order), str(shop.time)
    shop.time += payments.TOLERANCE + 1
    assert shop.send(body, timestamp=old).status_code == 401
    assert shop.status(order) == "new"


def test_future_timestamp_is_refused(shop, order):
    assert shop.send(shop.event(order), timestamp=str(shop.time + 301)).status_code == 401


@pytest.mark.parametrize("timestamp", ["", "abc", "-1", "1_800_000_000", "9" * 30])
def test_strange_timestamp_is_refused(shop, order, timestamp):
    # The signature is valid for this timestamp, so only the timestamp check can refuse it.
    assert shop.send(shop.event(order), timestamp=timestamp).status_code == 401


@pytest.mark.parametrize("signature", ["", "0" * 64, "zz"])
def test_bad_signature_is_refused_and_not_stored(shop, order, signature):
    assert shop.send(shop.event(order), signature=signature).status_code == 401
    assert shop.sql("SELECT count(*) FROM events") == [(0,)]


def test_changed_body_breaks_the_signature(shop, order):
    body = shop.event(order)
    signature = payments.sign("test-secret", str(shop.time), body)
    changed = body.replace(b"success", b"failed")
    assert shop.send(changed, signature=signature).status_code == 401


def test_missing_headers(shop, order):
    assert shop.client.post("/payments/callback", content=shop.event(order)).status_code == 401


@pytest.mark.parametrize("change", [{"amount": 1}, {"currency": "USD"}])
def test_wrong_money_is_rejected_and_stays_rejected(shop, order, change):
    body = shop.event(order, **change)
    for _ in range(2):
        response = shop.send(body)
        assert (response.status_code, response.json()) == (200, {"result": "rejected"})
    assert shop.status(order) == "new"
    assert shop.sql("SELECT count(*) FROM outbox WHERE dedupe_key LIKE 'event:%:alert'") == [(1,)]


def test_failed_then_paid(shop, order):
    assert shop.send(shop.event(order, status="failed")).json() == {"result": "failed"}
    assert shop.send(shop.event(order)).json() == {"result": "paid"}
    assert shop.status(order) == "paid"


def test_two_declines_do_not_break(shop, order):
    for _ in range(2):
        assert shop.send(shop.event(order, status="failed")).json() == {"result": "failed"}
    assert shop.send(shop.event(order)).json() == {"result": "paid"}


def test_late_decline_does_not_undo_a_payment(shop, order):
    shop.send(shop.event(order))
    assert shop.send(shop.event(order, status="failed")).json() == {"result": "ignored"}
    assert shop.status(order) == "paid"


def test_second_payment_needs_review(shop, order):
    shop.send(shop.event(order))
    assert shop.send(shop.event(order)).json() == {"result": "needs_review"}
    assert shop.sql("SELECT count(*) FROM outbox WHERE text LIKE '%double charge%'") == [(1,)]


def test_same_event_id_with_other_body_is_conflict(shop, order):
    shop.send(shop.event(order, event_id="e1"))
    assert shop.send(shop.event(order, event_id="e1", status="failed")).status_code == 409
    assert shop.status(order) == "paid"


def test_unknown_order_is_not_stored_so_a_retry_can_succeed(shop, order):
    assert shop.send(shop.event(order, order_id="missing", event_id="e1")).status_code == 404
    assert shop.sql("SELECT count(*) FROM events") == [(0,)]
    assert shop.send(shop.event(order, event_id="e1")).json() == {"result": "paid"}


@pytest.mark.parametrize("change", [{"amount": 70000.0}, {"amount": True}, {"status": "ok"}, {"extra": 1}])
def test_malformed_event_is_refused(shop, order, change):
    assert shop.send(shop.event(order, **change)).status_code == 422
    assert shop.status(order) == "new"


def test_parallel_copies_of_one_event(shop, order):
    body = shop.event(order)
    event = payments.Event.model_validate_json(body)
    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(lambda _: payments.process(shop.path, event, body, shop.time), range(16)))
    assert set(results) == {"paid"}
    assert shop.sql("SELECT count(*) FROM events") == [(1,)]


def test_failure_inside_the_transaction_saves_nothing(shop, order, monkeypatch):
    def broken(*args):
        raise RuntimeError("boom")

    body = shop.event(order)
    event = payments.Event.model_validate_json(body)
    with monkeypatch.context() as patch:
        patch.setattr(outbox, "enqueue", broken)
        with pytest.raises(RuntimeError):
            payments.process(shop.path, event, body, shop.time)
    assert shop.status(order) == "new"
    assert shop.sql("SELECT count(*) FROM events") == [(0,)]
    assert shop.send(body).json() == {"result": "paid"}


def test_signature_format_is_fixed():
    # Computed here without our own sign(), and pinned as a constant.
    expected = hmac.new(b"secret", b"1800000000.{}", hashlib.sha256).hexdigest()
    assert expected == "bb7079132825ac793cea8c013c1dd24d926b9b02132245b10588d9e5c0df70d7"
    assert payments.sign("secret", "1800000000", b"{}") == expected


@pytest.mark.parametrize("paid", [False, True])
def test_amount_of_a_decline_does_not_matter(shop, order, paid):
    if paid:
        shop.send(shop.event(order))
    answer = shop.send(shop.event(order, status="failed", amount=0)).json()
    assert answer == {"result": "ignored" if paid else "failed"}


def test_negative_amount_is_refused(shop, order):
    assert shop.send(shop.event(order, amount=-1)).status_code == 422


def test_logs_hold_no_personal_data_or_bodies(shop, caplog):
    with caplog.at_level(logging.DEBUG, logger="order_intake"):
        order = shop.order().json()
        shop.send(shop.event(order, event_id="secret-event"))
    assert "Test Buyer" not in caplog.text and "0670000000" not in caplog.text
    assert "secret-event" not in caplog.text
