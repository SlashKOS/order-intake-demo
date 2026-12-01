import httpx
import pytest

from order_intake import db, outbox


def test_message_is_sent_once_and_holds_no_personal_data(shop):
    shop.order()
    sent = []
    for _ in range(2):
        outbox.deliver_due(shop.path, sent.append, lambda: shop.time)
    assert len(sent) == 1
    assert "Test Buyer" not in sent[0] and "0670000000" not in sent[0]


def test_retry_then_success(shop):
    shop.order()
    calls = []

    def flaky(text):
        calls.append(text)
        if len(calls) == 1:
            raise outbox.SendError("HTTP 500")

    outbox.deliver_due(shop.path, flaky, lambda: shop.time)
    outbox.deliver_due(shop.path, flaky, lambda: shop.time)  # too early
    assert len(calls) == 1
    outbox.deliver_due(shop.path, flaky, lambda: shop.time + outbox.RETRY_SECONDS)
    assert shop.sql("SELECT status, attempts FROM outbox") == [("sent", 2)]


def test_dead_after_max_attempts_and_visible_to_admin(shop):
    shop.order()

    def broken(text):
        raise outbox.SendError("HTTP 500")

    for _ in range(outbox.MAX_ATTEMPTS + 2):
        outbox.deliver_due(shop.path, broken, lambda: shop.time)
        shop.time += outbox.RETRY_SECONDS
    assert shop.sql("SELECT status, attempts FROM outbox") == [("dead", outbox.MAX_ATTEMPTS)]
    assert "<td>dead</td>" in shop.client.get("/admin", auth=("admin", "test-password")).text


def test_one_bad_message_does_not_stop_the_next(shop):
    shop.order()
    shop.order(name="Second")
    sent = []

    def first_fails(text):
        sent.append(text)
        if len(sent) == 1:
            raise RuntimeError

    outbox.deliver_due(shop.path, first_fails, lambda: shop.time)
    assert shop.sql("SELECT status FROM outbox ORDER BY id") == [("pending",), ("sent",)]


def test_telegram_request_is_plain_text(monkeypatch):
    seen = {}

    def fake(url, json, timeout):
        seen.update(url=url, json=json)
        return httpx.Response(200)

    monkeypatch.setattr(httpx, "post", fake)
    outbox.telegram_sender("TOKEN", "42")("<b>hi</b>")
    assert seen["json"] == {"chat_id": "42", "text": "<b>hi</b>"}


def test_telegram_errors_never_show_the_token(monkeypatch):
    def fake(url, **kwargs):
        raise httpx.ConnectError(f"cannot reach {url}")

    monkeypatch.setattr(httpx, "post", fake)
    with pytest.raises(outbox.SendError) as error:
        outbox.telegram_sender("TOKEN", "42")("hi")
    assert "TOKEN" not in str(error.value)
    assert error.value.__suppress_context__


def test_retry_delay_starts_after_a_slow_send(shop):
    shop.order()

    def slow(text):
        shop.time += 100
        raise outbox.SendError("timeout")

    outbox.deliver_due(shop.path, slow, lambda: shop.time)
    assert shop.sql("SELECT next_at FROM outbox") == [(shop.time + outbox.RETRY_SECONDS,)]


def test_batch_is_limited(shop):
    for _ in range(outbox.BATCH + 1):
        shop.order()
    sent = []
    outbox.deliver_due(shop.path, sent.append, lambda: shop.time)
    assert len(sent) == outbox.BATCH


def test_telegram_error_status_is_a_failure(monkeypatch):
    monkeypatch.setattr(httpx, "post", lambda url, **kwargs: httpx.Response(500))
    with pytest.raises(outbox.SendError, match="HTTP 500"):
        outbox.telegram_sender("TOKEN", "42")("hi")


def test_enqueue_keeps_the_first_message(shop):
    with db.transaction(shop.path) as conn:
        outbox.enqueue(conn, "k", "first", shop.time)
        outbox.enqueue(conn, "k", "second", shop.time)
    assert shop.sql("SELECT text FROM outbox") == [("first",)]


def test_waiting_longest_goes_first(shop):
    with db.transaction(shop.path) as conn:
        outbox.enqueue(conn, "a", "retry", shop.time)
        outbox.enqueue(conn, "b", "older", shop.time - 10)
    sent = []
    outbox.deliver_due(shop.path, sent.append, lambda: shop.time)
    assert sent == ["older", "retry"]
