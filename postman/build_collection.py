"""Builds the Postman collection for the order intake demo.

Run: python postman/build_collection.py  ->  postman/order-intake.postman_collection.json
Each callback request signs its own body (HMAC-SHA256 over "timestamp.body") in a pre-request script.
"""

import json
from pathlib import Path

HERE = Path(__file__).parent

SIGN = """
const hmacLib = require('crypto-js');
function signedCallback(changes, options) {
  options = options || {};
  const body = Object.assign({
    event_id: pm.collectionVariables.get('event_id'),
    order_id: pm.collectionVariables.get('order_id'),
    status: 'success',
    amount: Number(pm.collectionVariables.get('amount')),
    currency: 'UAH'
  }, changes || {});
  const raw = JSON.stringify(body);
  const ts = String(Math.floor(Date.now() / 1000) + (options.shift || 0));
  let sig = hmacLib.HmacSHA256(ts + '.' + raw, pm.environment.get('payment_secret')).toString();
  if (options.badSignature) sig = '0'.repeat(64);
  pm.request.body.update(raw);
  pm.request.headers.upsert({ key: 'Content-Type', value: 'application/json' });
  if (!options.noHeaders) {
    pm.request.headers.upsert({ key: 'X-Timestamp', value: ts });
    pm.request.headers.upsert({ key: 'X-Signature', value: sig });
  }
}
"""


def tests(*lines):
    return {"listen": "test", "script": {"type": "text/javascript", "exec": list(lines)}}


def pre(*lines):
    return {"listen": "prerequest", "script": {"type": "text/javascript", "exec": list(lines)}}


def status(code, name=None):
    return f"pm.test('{name or 'HTTP ' + str(code)}', () => pm.response.to.have.status({code}));"


def result(value):
    return f"pm.test('result is {value}', () => pm.expect(pm.response.json().result).to.eql('{value}'));"


def request(name, method, path, events, body=None, auth=False):
    req = {
        "method": method,
        "header": [{"key": "Content-Type", "value": "application/json"}] if body is not None else [],
        "url": {"raw": "{{base_url}}" + path, "host": ["{{base_url}}"], "path": path.strip("/").split("/")},
    }
    if body is not None:
        req["body"] = {"mode": "raw", "raw": body}
    if auth:
        req["auth"] = {
            "type": "basic",
            "basic": [
                {"key": "username", "value": "admin", "type": "string"},
                {"key": "password", "value": "{{admin_password}}", "type": "string"},
            ],
        }
    return {"name": name, "event": events, "request": req}


def callback(name, js_call, *checks):
    return request(name, "POST", "/payments/callback", [pre(SIGN, js_call), tests(*checks)], body="{}")


ORDER = json.dumps(
    {
        "request_id": "{{request_id}}",
        "name": "Postman Buyer",
        "phone": "067 000 00 09",
        "items": [{"sku": "MUG", "qty": 2}],
    }
)

items = [
    {
        "name": "1. Orders",
        "item": [
            request("Health check", "GET", "/health", [tests(status(200))]),
            request(
                "Create order: price comes from the server",
                "POST",
                "/orders",
                [
                    pre("pm.collectionVariables.set('request_id', pm.variables.replaceIn('{{$guid}}'));"),
                    tests(
                        status(201),
                        "const o = pm.response.json();",
                        "pm.test('amount 2 x 350.00 UAH in kopecks', () => pm.expect(o.amount).to.eql(70000));",
                        "pm.collectionVariables.set('order_id', o.order_id);",
                        "pm.collectionVariables.set('amount', o.amount);",
                    ),
                ],
                body=ORDER,
            ),
            request(
                "Double click: same request gives the same order",
                "POST",
                "/orders",
                [
                    tests(
                        status(200),
                        "const o = pm.response.json();",
                        "pm.test('same order id', () => pm.expect(o.order_id).to.eql(pm.collectionVariables.get('order_id')));",
                        "pm.test('flagged as duplicate', () => pm.expect(o.duplicate).to.eql(true));",
                    )
                ],
                body=ORDER,
            ),
            request(
                "Same request id, other body: conflict",
                "POST",
                "/orders",
                [tests(status(409))],
                body=ORDER.replace("Postman Buyer", "Someone Else"),
            ),
            request(
                "Invalid phone is refused without echoing it",
                "POST",
                "/orders",
                [
                    tests(
                        status(422),
                        "pm.test('input is not echoed', () => pm.expect(pm.response.text()).to.not.include('12345'));",
                    )
                ],
                body=json.dumps(
                    {
                        "request_id": "{{$guid}}",
                        "name": "A",
                        "phone": "12345",
                        "items": [{"sku": "MUG", "qty": 1}],
                    }
                ),
            ),
        ],
    },
    {
        "name": "2. Payment callback security",
        "item": [
            callback(
                "No signature headers",
                "pm.collectionVariables.set('event_id', pm.variables.replaceIn('{{$guid}}')); signedCallback({}, {noHeaders: true});",
                status(401),
            ),
            callback("Wrong signature", "signedCallback({}, {badSignature: true});", status(401)),
            callback("Signature older than 5 minutes", "signedCallback({}, {shift: -600});", status(401)),
            callback("Timestamp 10 minutes in the future", "signedCallback({}, {shift: 600});", status(401)),
        ],
    },
    {
        "name": "3. Payment callback logic",
        "item": [
            callback("Successful payment", "signedCallback();", status(200), result("paid")),
            callback("Provider repeats the same callback", "signedCallback();", status(200), result("paid")),
            callback(
                "Same event id, changed body: conflict", "signedCallback({status: 'failed'});", status(409)
            ),
            callback(
                "Second successful payment: possible double charge",
                "signedCallback({event_id: pm.variables.replaceIn('{{$guid}}')});",
                status(200),
                result("needs_review"),
            ),
            callback(
                "Late decline does not undo the payment",
                "signedCallback({event_id: pm.variables.replaceIn('{{$guid}}'), status: 'failed'});",
                status(200),
                result("ignored"),
            ),
            callback(
                "Wrong amount is rejected",
                "signedCallback({event_id: pm.variables.replaceIn('{{$guid}}'), order_id: pm.collectionVariables.get('order_id'), amount: 1});",
                status(200),
                result("rejected"),
            ),
            callback(
                "Wrong currency is rejected",
                "signedCallback({event_id: pm.variables.replaceIn('{{$guid}}'), currency: 'USD'});",
                status(200),
                result("rejected"),
            ),
            callback(
                "Unknown order: 404 so the provider retries",
                "signedCallback({event_id: pm.variables.replaceIn('{{$guid}}'), order_id: 'missing'});",
                status(404),
            ),
        ],
    },
    {
        "name": "4. Admin",
        "item": [
            request("Admin without password", "GET", "/admin", [tests(status(401))]),
            {
                **request("Admin with a wrong password", "GET", "/admin", [tests(status(401))]),
                "request": {
                    **request("x", "GET", "/admin", [])["request"],
                    "auth": {
                        "type": "basic",
                        "basic": [
                            {"key": "username", "value": "admin", "type": "string"},
                            {"key": "password", "value": "wrong-password", "type": "string"},
                        ],
                    },
                },
            },
            request(
                "Admin shows the payment to check",
                "GET",
                "/admin",
                [
                    tests(
                        status(200),
                        "pm.test('needs_review is listed', () => pm.expect(pm.response.text()).to.include('needs_review'));",
                        "pm.test('rejected is listed', () => pm.expect(pm.response.text()).to.include('rejected'));",
                    )
                ],
                auth=True,
            ),
        ],
    },
]

collection = {
    "info": {
        "name": "Order intake demo: orders and payment callbacks",
        "description": "Checks idempotent order creation and signed payment callbacks. Synthetic data only.",
        "schema": "https://schema.getpostman.com/json/collection/v2.1.0/collection.json",
    },
    "item": items,
    "variable": [{"key": k, "value": ""} for k in ("request_id", "order_id", "amount", "event_id")],
}
environment = {
    "name": "local",
    "values": [
        {"key": "base_url", "value": "http://127.0.0.1:8000", "enabled": True},
        {"key": "payment_secret", "value": "postman-demo-secret", "enabled": True},
        {"key": "admin_password", "value": "postman-demo-password", "enabled": True},
    ],
}
(HERE / "order-intake.postman_collection.json").write_text(
    json.dumps(collection, indent=2) + "\n", encoding="utf-8"
)
(HERE / "local.postman_environment.json").write_text(
    json.dumps(environment, indent=2) + "\n", encoding="utf-8"
)
print("written")
