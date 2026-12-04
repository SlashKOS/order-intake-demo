# Order intake demo: design (minimum version)

Purpose: a small, honest integration: form -> validated order -> payment callback -> notification.
Everything is synthetic. No real payment provider, no card data.

1. `POST /orders` (JSON): `request_id` (UUID from the form), name, phone, items `[{sku, qty}]`.
   Prices come from a server-side catalog; money is integer kopecks; the phone is normalised to `+380XXXXXXXXX`.
2. Same `request_id` + same normalised body -> same order; different body -> 409.
   Same phone + items within 10 min -> a new order flagged `possible_duplicate_of` (visible to staff only).
3. `POST /payments/callback`: HMAC-SHA256 over `timestamp + "." + raw body`, constant-time compare.
   Bad signature or timestamp -> 401, not stored.
   The 5 min window applies to each delivery attempt: the sender re-signs every retry with a fresh timestamp.
   Providers that do not re-sign need a different adapter; `event_id` is the main replay protection.
   Events are compared by SHA-256 of the raw body: same id + same body -> the stored result, same id + other body -> 409.
   Success with wrong amount/currency: stored as `rejected`, alert, 200, order unchanged.
   Unknown order -> 404, not stored, so a retry can succeed.
4. States: `new -> paid | failed`, `failed -> paid`. `paid` is final: a late `failed` is `ignored`;
   a second success with another `event_id` is `needs_review` plus an alert (possible double charge).
5. Outbox: written in the same transaction as the change, `UNIQUE(dedupe_key)` with `ON CONFLICT DO NOTHING`.
   One worker process; the HTTP send is outside any DB transaction. Fixed retry delay, after 5 attempts (about 2 min) -> `dead`, no requeue.
   Delivery is at-least-once (a crash between send and mark may repeat a message).
6. SQLite: one connection per operation, explicit `BEGIN IMMEDIATE`, WAL, foreign keys, `busy_timeout`.
   DB code runs in a thread pool.
7. Mock provider (`DEMO_MODE=1` only) is like the demo protocol and sends through the HTTP endpoint (in-process ASGI).
   Demo mode uses a random secret and forces dry-run notifications.
8. Security: uuid4 order ids; 16 KB body limit counted while streaming; 1-20 items, qty 1-99, name <= 100;
   HTML escaped; plain-text Telegram messages without name/phone (the optional Google Sheet holds them: it is the owner's private staff sheet); application logs hold ids and statuses only (the uvicorn access log has IPs and paths);
   no start without secret and admin password; admin and CSV behind HTTP Basic.

9. Google Sheets channel (optional): outbox column `channel` (`telegram|sheets`, added on start to older DBs);
   one sheets message per event (`order:{id}:created:sheets`, `order:{id}:paid:sheets`, ...) holding only the order id.
   The sender reads the current order and upserts the full row: `values.get A:A`, first match -> `values.update`,
   else `values.append` with `INSERT_ROWS`; header written when row 1 is empty; `valueInputOption=RAW`; tab name quoted.
   A 401 drops the cached token. Demo mode turns the channel off (Google is never called).
   Auth: service-account JWT (RS256, PyJWT) -> access token cached until expiry. HTTP timeout 10 s (one worker).

Next steps for a real project: a provider adapter, reconciliation with provider reports, a manual review screen,
rate limiting at the proxy, CRM.
