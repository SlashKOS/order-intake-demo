"""HTTP layer: reads requests, calls the modules, turns results into responses."""

import asyncio
import json
import logging
import secrets
import sqlite3
import time
import uuid
from contextlib import asynccontextmanager

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool

from . import db, orders, outbox, pages, payments, sheets
from .config import ConfigError

log = logging.getLogger(__name__)
MAX_BODY = 16 * 1024
POLL_SECONDS = 2


async def read_body(request):
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY:
            raise HTTPException(413, "body too large")
    return body


def parse(model, body):
    try:
        return model.model_validate_json(body)
    except ValidationError as exc:
        # Full values are never sent back; unknown keys come from the sender, so they are not named either.
        errors = [
            {
                "field": "" if e["type"] == "extra_forbidden" else ".".join(map(str, e["loc"])),
                "error": e["msg"],
            }
            for e in exc.errors()
        ]
        raise HTTPException(422, errors) from None


def create_app(settings, clock=time.time, sender=None, run_worker=True):
    logging.getLogger("httpx").setLevel(logging.WARNING)  # its INFO lines contain the bot token
    path = settings.db_path
    if sender is None:
        if settings.telegram_token and settings.telegram_chat_id and not settings.demo_mode:
            sender = outbox.telegram_sender(settings.telegram_token, settings.telegram_chat_id)
        else:
            sender = outbox.dry_run_sender
        if settings.sheets_enabled:
            try:
                key = sheets.load_key(settings.sheets_key_file)
            except (OSError, ValueError, KeyError) as exc:
                raise ConfigError(f"SHEETS_KEY_FILE cannot be read: {type(exc).__name__}") from None
            client = httpx.Client(timeout=10)  # one worker: a slow sheet must not hold Telegram for long
            sender = {
                "telegram": sender,
                "sheets": sheets.sheets_sender(
                    path,
                    settings.sheets_spreadsheet_id,
                    sheets.ServiceAccount(key, client),
                    client,
                    settings.sheets_tab,
                ),
            }

    def now():
        return int(clock())

    async def worker():
        while True:
            try:
                await run_in_threadpool(outbox.deliver_due, path, sender, clock)
            except Exception as exc:
                log.error("outbox worker error=%s", type(exc).__name__)
            await asyncio.sleep(POLL_SECONDS)

    @asynccontextmanager
    async def lifespan(app):
        db.init(path)
        task = asyncio.create_task(worker()) if run_worker else None
        yield
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    app = FastAPI(
        title="Order intake demo", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None
    )
    basic = HTTPBasic()

    @app.exception_handler(sqlite3.OperationalError)
    async def database_busy(request, exc):
        log.error("database error=%s", exc)
        return JSONResponse({"detail": "try again later"}, status_code=503)

    def admin(credentials: HTTPBasicCredentials = Depends(basic)):  # noqa: B008
        user_ok = secrets.compare_digest(credentials.username.encode(), b"admin")
        pass_ok = secrets.compare_digest(credentials.password.encode(), settings.admin_password.encode())
        if not (user_ok and pass_ok):
            raise HTTPException(401, headers={"WWW-Authenticate": "Basic"})

    @app.get("/health")
    def health():
        with db.connect(path) as conn:
            conn.execute("SELECT 1 FROM orders LIMIT 1")
        return {"status": "ok"}

    @app.get("/", response_class=HTMLResponse)
    def form():
        return pages.form_page(settings.demo_mode)

    @app.post("/orders")
    async def new_order(request: Request):
        order = parse(orders.OrderIn, await read_body(request))
        try:
            row, created = await run_in_threadpool(
                orders.create_order, path, order, now(), settings.sheets_enabled
            )
        except orders.Conflict as exc:
            raise HTTPException(409, str(exc)) from None
        log.info("order id=%s created=%s", row["id"], created)
        return JSONResponse(
            {
                "order_id": row["id"],
                "amount": row["amount"],
                "currency": row["currency"],
                "status": row["status"],
                "duplicate": not created,
            },
            status_code=201 if created else 200,
        )

    @app.post("/payments/callback")
    async def callback(request: Request):
        body = await read_body(request)
        try:
            payments.verify(
                settings.payment_secret,
                request.headers.get("x-timestamp", ""),
                request.headers.get("x-signature", ""),
                body,
                now(),
            )
        except payments.BadSignature:
            log.warning("callback rejected: signature or timestamp")
            raise HTTPException(401, "bad signature or timestamp") from None
        event = parse(payments.Event, body)
        try:
            result = await run_in_threadpool(
                payments.process, path, event, body, now(), settings.sheets_enabled
            )
        except payments.UnknownOrder:
            log.warning("callback for an unknown order")
            raise HTTPException(404, "unknown order") from None
        except orders.Conflict as exc:
            log.warning("callback conflict: event id reused")
            raise HTTPException(409, str(exc)) from None
        log.info("callback result=%s", result)
        return {"result": result}

    def all_orders(conn):
        return conn.execute("SELECT * FROM orders ORDER BY created_at DESC, rowid DESC").fetchall()

    @app.get("/admin", response_class=HTMLResponse, dependencies=[Depends(admin)])
    def admin_orders():
        with db.connect(path) as conn:
            review = conn.execute(
                "SELECT event_id, order_id, result FROM events WHERE result IN ('rejected', 'needs_review') "
                "ORDER BY received_at DESC"
            ).fetchall()
            waiting = conn.execute(
                "SELECT channel, text, status, attempts FROM outbox WHERE status != 'sent' ORDER BY id"
            ).fetchall()
            return pages.admin_page(all_orders(conn), review, waiting)

    @app.get("/admin/orders.csv", dependencies=[Depends(admin)])
    def admin_csv():
        with db.connect(path) as conn:
            text = pages.orders_csv(all_orders(conn))
        headers = {"Content-Disposition": 'attachment; filename="orders.csv"'}
        return Response(text, media_type="text/csv; charset=utf-8", headers=headers)

    if settings.demo_mode:
        add_mock_provider(app, settings, now)
    return app


def add_mock_provider(app, settings, now):
    """Plays the payment provider: builds signed callbacks and sends them through the HTTP endpoint."""

    def get_order(order_id):
        with db.connect(settings.db_path) as conn:
            row = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
        if not row:
            raise HTTPException(404, "unknown order")
        return row

    @app.get("/mock-pay/{order_id}", response_class=HTMLResponse)
    def mock_page(order_id: str):
        return pages.mock_page(get_order(order_id)["id"])

    @app.post("/mock-pay/{order_id}", response_class=HTMLResponse)
    async def mock_send(order_id: str, request: Request):
        order = await run_in_threadpool(get_order, order_id)
        action = (await read_body(request)).decode("ascii", "replace").removeprefix("action=")
        if action not in pages.MOCK_ACTIONS:
            raise HTTPException(422, "unknown action")

        def event(**changes):
            data = {
                "event_id": str(uuid.uuid4()),
                "order_id": order["id"],
                "status": "success",
                "amount": order["amount"],
                "currency": order["currency"],
            }
            return json.dumps(data | changes).encode()

        first = event()
        bodies = {
            "success": [first],
            "decline": [event(status="failed")],
            "duplicate": [first, first],
            "double_charge": [first, event()],
            "wrong_signature": [first],
            "wrong_amount": [event(amount=order["amount"] + 1)],
        }[action]

        results = []
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://demo") as client:
            for body in bodies:
                timestamp = str(now())
                signature = payments.sign(settings.payment_secret, timestamp, body)
                if action == "wrong_signature":
                    signature = "0" * 64
                headers = {"X-Timestamp": timestamp, "X-Signature": signature}
                response = await client.post("/payments/callback", content=body, headers=headers)
                results.append({"http": response.status_code, "answer": response.json()})
        return pages.mock_page(order["id"], results)
