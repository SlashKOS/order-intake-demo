"""HTML pages. Every value is escaped; page scripts only use textContent."""

import csv
import io
import json
from datetime import UTC, datetime
from html import escape

from .orders import CATALOG, money

STYLE = """<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<style>body{font:16px/1.5 'Segoe UI',system-ui,sans-serif;max-width:980px;margin:32px auto;padding:0 16px;
color:#0f172a;background:#f1f5f9}h1{font-size:28px;margin:0 0 16px}h2{font-size:20px;margin:28px 0 10px}
form,pre,table{background:#fff;border-radius:12px;box-shadow:0 1px 3px rgba(15,23,42,.12)}
form{padding:16px 20px}label{display:block;margin:12px 0}
input{font:inherit;padding:8px 12px;margin:4px 0;border:1px solid #cbd5e1;border-radius:8px}
button{font:inherit;font-weight:600;padding:9px 16px;margin:4px 0;border:0;border-radius:8px;background:#1d4ed8;color:#fff;cursor:pointer}
table{border-collapse:collapse;display:block;overflow-x:auto;width:max-content;max-width:100%}
th{background:#1e293b;color:#f8fafc;font-weight:600}td,th{padding:9px 12px;text-align:left;border-bottom:1px solid #e2e8f0}
.note{background:#fef3c7;border-radius:8px;padding:8px 12px}pre{padding:14px;white-space:pre-wrap}
a{color:#1d4ed8}pre:empty{display:none}</style>"""
NOTE = '<p class="note">Demo: synthetic data only. Do not enter real personal or card data.</p>'

FORM_SCRIPT = """<script>
let requestId = crypto.randomUUID();
const form = document.getElementById('f'), out = document.getElementById('out');
const pay = document.getElementById('pay');
// A changed form is a new order; pressing the button again without changes is the same order.
form.addEventListener('input', () => { requestId = crypto.randomUUID(); if (pay) pay.hidden = true; });
form.addEventListener('submit', async (e) => {
  e.preventDefault();
  const items = [...form.querySelectorAll('[data-sku]')]
    .map(i => ({sku: i.dataset.sku, qty: Number(i.value)})).filter(i => i.qty > 0);
  try {
    const r = await fetch('/orders', {method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({request_id: requestId, name: form.elements.name.value,
        phone: form.elements.phone.value, items})});
    if (r.status >= 500) throw new Error('server');
    const data = await r.json();
    out.textContent = JSON.stringify(data, null, 2);
    if (pay && data.order_id) { pay.href = '/mock-pay/' + data.order_id; pay.hidden = false; }
  } catch (err) { out.textContent = 'No answer from the shop. Press the button again: no second order will be created.'; }
});
</script>"""


def form_page(demo):
    rows = "".join(
        f'<label>{escape(title)}, {money(price)} UAH <input type="number" min="0" max="99" value="0" '
        f'data-sku="{escape(sku)}"></label>'
        for sku, (title, price) in CATALOG.items()
    )
    pay = '<p><a id="pay" hidden>Open the mock payment page</a></p>' if demo else ""
    return (
        f"<!doctype html><title>Order</title>{STYLE}<h1>New order</h1>{NOTE if demo else ''}"
        '<form id="f"><label>Name <input name="name" required maxlength="100"></label>'
        '<label>Phone <input name="phone" required placeholder="067 000 00 00"></label>'
        f'{rows}<button>Order</button></form><pre id="out"></pre>{pay}{FORM_SCRIPT}'
    )


MOCK_ACTIONS = {
    "success": "Successful payment",
    "decline": "Decline",
    "duplicate": "Same successful callback twice",
    "double_charge": "Two different successful payments",
    "wrong_signature": "Wrong signature",
    "wrong_amount": "Wrong amount",
}


def mock_page(order_id, results=None):
    buttons = "".join(
        f'<button name="action" value="{escape(key)}">{escape(label)}</button><br>'
        for key, label in MOCK_ACTIONS.items()
    )
    log = f"<pre>{escape(json.dumps(results, indent=2))}</pre>" if results is not None else ""
    return (
        f"<!doctype html><title>Mock payment</title>{STYLE}<h1>Mock payment provider</h1>{NOTE}"
        f'<p>Order {escape(order_id)}</p><form method="post">{buttons}</form>{log}'
    )


def _table(headers, rows):
    head = "".join(f"<th>{escape(h)}</th>" for h in headers)
    body = "".join(
        "<tr>" + "".join(f"<td>{escape(str(v if v is not None else ''))}</td>" for v in row) + "</tr>"
        for row in rows
    )
    return f"<table><tr>{head}</tr>{body}</table>"


def _short(value):
    """First 8 characters of an id: enough to tell orders apart on screen (the CSV keeps full ids)."""
    return value[:8] if value else value


def admin_page(orders, review, outbox_rows):
    order_rows = []
    for order in orders:
        cells = list(order_cells(order))
        cells[0], cells[-1] = _short(cells[0]), _short(cells[-1])
        order_rows.append(cells)
    return (
        f"<!doctype html><title>Orders</title>{STYLE}<h1>Orders</h1>"
        '<p><a href="/admin/orders.csv">Download CSV (full ids)</a></p>'
        + _table(ORDER_COLUMNS, order_rows)
        + "<h2>Payments to check</h2>"
        + _table(["event", "order", "result"], ((_short(e[0]), _short(e[1]), e[2]) for e in review))
        + (
            "<h2>Notifications not delivered</h2>"
            + _table(["channel", "text", "status", "attempts"], (tuple(o) for o in outbox_rows))
            if outbox_rows
            else "<h2>Notifications</h2><p>All delivered.</p>"
        )
    )


ORDER_COLUMNS = [
    "id",
    "created_utc",
    "status",
    "name",
    "phone",
    "items",
    "amount",
    "currency",
    "duplicate_of",
]


def order_cells(order):
    created = datetime.fromtimestamp(order["created_at"], UTC).strftime("%Y-%m-%d %H:%M:%S")
    items = ", ".join(f"{sku} x{qty}" for sku, qty in json.loads(order["items"]))
    return (
        order["id"],
        created,
        order["status"],
        order["name"],
        order["phone"],
        items,
        money(order["amount"]),
        order["currency"],
        order["possible_duplicate_of"],
    )


def safe_cell(value):
    """A leading quote stops spreadsheets from running the cell as a formula."""
    text = "" if value is None else str(value)
    risky = text.lstrip()[:1] in tuple("=+-@＝＋－＠") or text[:1] in ("\t", "\r", "\n")
    return "'" + text if text and risky else text


def orders_csv(orders):
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(ORDER_COLUMNS)
    for order in orders:
        writer.writerow([safe_cell(v) for v in order_cells(order)])
    return "﻿" + out.getvalue()
