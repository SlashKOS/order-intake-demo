import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest

from order_intake import orders


def test_price_comes_from_the_server(shop):
    response = shop.order(items=[{"sku": "MUG", "qty": 2}, {"sku": "BAG", "qty": 1}])
    assert response.status_code == 201
    assert response.json()["amount"] == 2 * 35000 + 45050
    assert response.json()["status"] == "new"


@pytest.mark.parametrize("phone", ["0670000000", "+38 (067) 000-00-00", "380670000000"])
def test_phone_is_normalised(shop, phone):
    assert shop.order(phone=phone).status_code == 201
    assert shop.sql("SELECT phone FROM orders") == [("+380670000000",)]


@pytest.mark.parametrize(
    "bad",
    [
        {"phone": "12345"},
        {"phone": "+48123456789"},
        {"phone": "067000000a"},
        {"name": "   "},
        {"name": "x" * 101},
        {"name": "a\x00b"},
        {"items": []},
        {"items": [{"sku": "NOPE", "qty": 1}]},
        {"items": [{"sku": "MUG", "qty": 0}]},
        {"items": [{"sku": "MUG", "qty": 100}]},
        {"items": [{"sku": "MUG", "qty": 1.5}]},
        {"items": [{"sku": "MUG", "qty": 1, "price": 1}]},
        {"items": [{"sku": "MUG", "qty": 1}] * 21},
        {"request_id": "not-a-uuid"},
        {"amount": 1},
    ],
)
def test_bad_input_is_refused(shop, bad):
    assert shop.order(**bad).status_code == 422
    assert shop.sql("SELECT count(*) FROM orders") == [(0,)]


def test_error_does_not_echo_personal_data(shop):
    assert "067000000a" not in shop.order(phone="067000000a").text


def test_not_json(shop):
    assert shop.client.post("/orders", content=b"{").status_code == 422


def test_big_body_is_refused(shop):
    assert shop.client.post("/orders", content=b"x" * 20000).status_code == 413


def test_big_chunked_body_is_refused(shop):
    chunks = (b"x" * 1000 for _ in range(20))
    assert shop.client.post("/orders", content=chunks).status_code == 413


def test_same_request_gives_same_order(shop):
    request_id = str(uuid.uuid4())
    first, second = shop.order(request_id=request_id), shop.order(request_id=request_id)
    assert (first.status_code, second.status_code) == (201, 200)
    assert first.json()["order_id"] == second.json()["order_id"]
    assert second.json()["duplicate"] is True
    assert shop.sql("SELECT count(*) FROM outbox") == [(1,)]


def test_same_request_id_with_other_body_is_conflict(shop):
    request_id = str(uuid.uuid4())
    shop.order(request_id=request_id)
    assert shop.order(request_id=request_id, name="Other").status_code == 409


def test_equal_cart_in_other_order_of_lines_is_same_request(shop):
    request_id = str(uuid.uuid4())
    items = [{"sku": "MUG", "qty": 1}, {"sku": "BAG", "qty": 1}]
    shop.order(request_id=request_id, items=items)
    assert shop.order(request_id=request_id, items=items[::-1]).status_code == 200


def test_possible_duplicate_is_a_new_order_flagged_for_staff(shop):
    first = shop.order().json()
    second = shop.order()
    assert second.status_code == 201
    assert second.json()["order_id"] != first["order_id"]
    assert first["order_id"] not in second.text
    flags = dict(shop.sql("SELECT id, possible_duplicate_of FROM orders"))
    assert flags == {first["order_id"]: None, second.json()["order_id"]: first["order_id"]}


def test_no_flag_after_the_window(shop):
    shop.order()
    shop.time += orders.DUPLICATE_WINDOW + 1
    second = shop.order().json()
    assert shop.sql("SELECT possible_duplicate_of FROM orders WHERE id = ?", second["order_id"]) == [(None,)]


def test_parallel_identical_requests_create_one_order(shop):
    order = orders.OrderIn(
        request_id=uuid.uuid4(), name="A", phone="0670000000", items=[{"sku": "MUG", "qty": 1}]
    )
    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(lambda _: orders.create_order(shop.path, order, shop.time), range(16)))
    assert sum(created for _, created in results) == 1
    assert shop.sql("SELECT count(*) FROM orders") == [(1,)]


@pytest.mark.parametrize("change", [{"phone": "0671111111"}, {"items": [{"sku": "BAG", "qty": 2}]}])
def test_other_phone_or_cart_is_not_a_duplicate(shop, change):
    shop.order()
    second = shop.order(**change).json()
    assert shop.sql("SELECT possible_duplicate_of FROM orders WHERE id = ?", second["order_id"]) == [(None,)]


def test_same_sku_twice_becomes_one_line(shop):
    shop.order(items=[{"sku": "MUG", "qty": 1}, {"sku": "MUG", "qty": 2}])
    assert shop.sql("SELECT items, amount FROM orders") == [('[["MUG", 3]]', 105000)]


def test_body_just_over_the_limit(shop):
    assert shop.client.post("/orders", content=b"x" * (16 * 1024)).status_code == 422
    assert shop.client.post("/orders", content=b"x" * (16 * 1024 + 1)).status_code == 413


def test_unknown_key_is_not_echoed(shop):
    assert "0671234" not in shop.order(**{"0671234": 1}).text


def test_name_pasted_from_word_is_accepted(shop):
    assert shop.order(name="Демʼян Тест").status_code == 201
