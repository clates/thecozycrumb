"""The Cozy Crumb order backend.

POST /api/orders  checks an order against the website's menu and calendar, saves it, answers, and
                  then emails it to Ashley and the customer in the background.
GET  /api/healthz 200 only when the database works and, while ordering is on, email is set up.

Settings (environment variables, kept in /srv/thecozycrumb/.env on the server, never in this repo):
  DATABASE_URL     postgresql://...
  ORDERS_ENABLED   1 (default) accepts orders, 0 refuses them with a 503 and saves nothing
  SMTP_TOKEN       Proton SMTP token for SMTP_USERNAME. Required while ordering is on.
  SMTP_HOST        default smtp.protonmail.ch
  SMTP_PORT        default 587 (STARTTLS)
  SMTP_USERNAME    default orders@ashleylates.com. Also the From address and where orders go.
  CUSTOMER_EMAILS_PER_DAY                default 40: customer copies in 24 hours, in all
  CUSTOMER_EMAILS_PER_RECIPIENT_PER_DAY  default 2: customer copies in 24 hours to one address
  EMAIL_RETRY_DAYS  default 7: how long a failed email keeps being retried
  EMAIL_DRY_RUN    1 only in CI: logs emails instead of sending them. Never on the server, or orders
                   would be saved without Ashley hearing about them.
  SITE_URL         where to read the menu and calendar (default http://web:8080, the website container)
"""

import asyncio
import json
import smtplib
import ssl
import logging
import os
import re
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import psycopg
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, ValidationError

from . import emails
from .menu import (day_problem, money, parse_blocked_days, parse_calendar_rules, parse_menu,
                   parse_radio_options)

log = logging.getLogger("cozy")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

DATABASE_URL = os.environ.get("DATABASE_URL", "")
ORDERS_ENABLED = os.environ.get("ORDERS_ENABLED", "1") == "1"
EMAIL_DRY_RUN = os.environ.get("EMAIL_DRY_RUN") == "1"
SMTP_HOST = os.environ.get("SMTP_HOST", "smtp.protonmail.ch")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "587"))
SMTP_USERNAME = os.environ.get("SMTP_USERNAME", "orders@ashleylates.com")
SMTP_TOKEN = os.environ.get("SMTP_TOKEN", "")
SMTP_TOKEN_PLACEHOLDER = "replace-with-proton-smtp-token"
PER_DAY = int(os.environ.get("CUSTOMER_EMAILS_PER_DAY", "40"))
PER_RECIPIENT = int(os.environ.get("CUSTOMER_EMAILS_PER_RECIPIENT_PER_DAY", "2"))
RETRY_DAYS = float(os.environ.get("EMAIL_RETRY_DAYS", "7"))
SITE_URL = os.environ.get("SITE_URL", "http://web:8080").rstrip("/")
TZ = ZoneInfo("America/New_York")

# Each runs at every start, so each must be safe to repeat and work with the previous app version.
MIGRATIONS = [
    """CREATE TABLE IF NOT EXISTS orders (
        id serial PRIMARY KEY,
        created_at timestamptz NOT NULL DEFAULT now(),
        order_key text NOT NULL UNIQUE,
        status text NOT NULL DEFAULT 'new',
        name text NOT NULL,
        email text NOT NULL,
        phone text NOT NULL DEFAULT '',
        method text NOT NULL,
        address text NOT NULL DEFAULT '',
        day date NOT NULL,
        pay text NOT NULL,
        notes text NOT NULL DEFAULT '',
        items jsonb NOT NULL,
        total_cents integer NOT NULL
    )""",
    # Order emails. email_wanted is false for orders saved before emails existed.
    """ALTER TABLE orders
        ADD COLUMN IF NOT EXISTS email_wanted boolean NOT NULL DEFAULT false,
        ADD COLUMN IF NOT EXISTS owner_emailed_at timestamptz,
        ADD COLUMN IF NOT EXISTS customer_emailed_at timestamptz,
        ADD COLUMN IF NOT EXISTS customer_skipped text,
        ADD COLUMN IF NOT EXISTS email_attempts integer NOT NULL DEFAULT 0,
        ADD COLUMN IF NOT EXISTS next_email_at timestamptz,
        ADD COLUMN IF NOT EXISTS last_email_error text,
        ADD COLUMN IF NOT EXISTS email_gave_up_at timestamptz""",
    """CREATE INDEX IF NOT EXISTS orders_email_due ON orders (next_email_at)
        WHERE email_wanted AND email_gave_up_at IS NULL""",
]

# Must match the order form's radio values in index.html (checked by app/tests/test_rules.py).
METHODS = ("Porch pickup in Herndon", "Local delivery")
PAYS = ("Venmo", "Cash at pickup/delivery")
# One plain address. Quotes, commas, <>, % and ! are left out on purpose: mail software can read them
# as a different or second recipient.
_LOCAL, _LABEL = r"[A-Za-z0-9_+'&=~-]+", r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
EMAIL_RE = re.compile(rf"(?=[^@]{{1,64}}@){_LOCAL}(?:\.{_LOCAL})*@(?:{_LABEL}\.)+(?=[A-Za-z]){_LABEL}")

CLOSED = "Ordering on the website is paused. Please email your order to orders@ashleylates.com."
PRICES_CHANGED = ("Prices have changed since you added these to your cart. Please refresh the page "
                  "and check your new total before ordering.")


def db():
    return psycopg.connect(DATABASE_URL, autocommit=True, connect_timeout=5)


# ---- Menu, ordering options and calendar, read from the website (cached for a minute) ----
_site_cache: dict = {}


async def site_rules():
    # "at" starts missing rather than 0: the monotonic clock counts from boot, so a server that
    # started less than a minute ago would otherwise never load the menu.
    if "at" not in _site_cache or time.monotonic() - _site_cache["at"] > 60:
        async with httpx.AsyncClient(timeout=5) as c:
            html = (await c.get(f"{SITE_URL}/index.html")).raise_for_status().text
            blocked_js = (await c.get(f"{SITE_URL}/blocked-days.js")).raise_for_status().text
            script_js = (await c.get(f"{SITE_URL}/script.js")).raise_for_status().text
        menu = parse_menu(html)
        if not menu:
            raise RuntimeError("no menu items found on the website")
        _site_cache.update(at=time.monotonic(), menu=menu, blocked=parse_blocked_days(blocked_js),
                           rules=parse_calendar_rules(script_js))
    return _site_cache["menu"], _site_cache["blocked"], _site_cache["rules"]


# ---- Email ----
def smtp_send(msg):
    """Blocking, so it runs in a thread. STARTTLS with certificate checks."""
    with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=30) as s:
        s.starttls(context=ssl.create_default_context())
        s.login(SMTP_USERNAME, SMTP_TOKEN)
        s.send_message(msg)


async def send(msg):
    if EMAIL_DRY_RUN:
        log.info("dry run email to=%s subject=%s", msg["To"], msg["Subject"])
        return
    await asyncio.to_thread(smtp_send, msg)


ROW = ("id, name, email, phone, method, address, day, pay, notes, items, total_cents, "
       "owner_emailed_at, customer_emailed_at, customer_skipped, created_at")


def order_from_row(row) -> dict:
    keys = [k.strip() for k in ROW.split(",")]
    o = dict(zip(keys, row))
    o["number"] = f"CC-{1000 + o['id']}"
    return o


def retry_delay_minutes(attempts: int) -> int:
    """1, 2, 4, 8 ... minutes, at most 6 hours between tries."""
    return min(2 ** max(attempts - 1, 0), 360)


def customer_copy_allowed(conn, email: str) -> str | None:
    """None if the customer's copy may go out, else why not."""
    total, mine = conn.execute(
        "SELECT count(*), count(*) FILTER (WHERE lower(email) = lower(%s)) FROM orders "
        "WHERE customer_emailed_at > now() - interval '1 day'", (email,)).fetchone()
    if total >= PER_DAY:
        return f"daily limit of {PER_DAY} customer emails reached"
    if mine >= PER_RECIPIENT:
        return f"daily limit of {PER_RECIPIENT} emails to this address reached"
    return None


def claim(order_id: int):
    """Takes the order's emails for the next 5 minutes, so two senders never send the same email."""
    with db() as conn:
        row = conn.execute(
            f"UPDATE orders SET next_email_at = now() + interval '5 minutes' WHERE id = %s "
            "AND email_wanted AND email_gave_up_at IS NULL AND next_email_at <= now() "
            f"RETURNING {ROW}", (order_id,)).fetchone()
    return row and order_from_row(row)


async def deliver(o: dict):
    """Sends whichever of the two emails hasn't gone out yet. Only call it on a claimed order."""
    domain = SMTP_USERNAME.split("@")[-1]
    try:
        if o["owner_emailed_at"] is None:
            await send(emails.build_message(o, True, SMTP_USERNAME, SMTP_USERNAME, domain))
            with db() as conn:
                conn.execute("UPDATE orders SET owner_emailed_at = now() WHERE id = %s", (o["id"],))
        if o["customer_emailed_at"] is None and o["customer_skipped"] is None:
            with db() as conn:
                why_not = customer_copy_allowed(conn, o["email"])
                if why_not:
                    log.warning("order %s: customer copy not sent, %s", o["number"], why_not)
                    conn.execute("UPDATE orders SET customer_skipped = %s WHERE id = %s", (why_not, o["id"]))
            if not why_not:
                await send(emails.build_message(o, False, SMTP_USERNAME, SMTP_USERNAME, domain))
                with db() as conn:
                    conn.execute("UPDATE orders SET customer_emailed_at = now() WHERE id = %s", (o["id"],))
        with db() as conn:
            conn.execute("UPDATE orders SET next_email_at = NULL, last_email_error = NULL WHERE id = %s", (o["id"],))
    except Exception as e:
        err = f"{type(e).__name__}: {e}"[:500]
        with db() as conn:
            attempts, created = conn.execute(
                "UPDATE orders SET email_attempts = email_attempts + 1, last_email_error = %s "
                "WHERE id = %s RETURNING email_attempts, created_at", (err, o["id"])).fetchone()
            if datetime.now(created.tzinfo) - created > timedelta(days=RETRY_DAYS):
                conn.execute("UPDATE orders SET email_gave_up_at = now(), next_email_at = NULL WHERE id = %s", (o["id"],))
                log.error("order %s: GAVE UP emailing after %s tries: %s", o["number"], attempts, err)
            else:
                wait = retry_delay_minutes(attempts)
                conn.execute("UPDATE orders SET next_email_at = now() + make_interval(mins => %s) "
                             "WHERE id = %s", (wait, o["id"]))
                log.error("order %s: email failed (try %s), retrying in %s min: %s", o["number"], attempts, wait, err)


async def deliver_now(order_id: int):
    o = claim(order_id)
    if o:
        await deliver(o)


async def retry_unsent():
    """Every minute, sends emails that are due: failed ones after their wait, or ones whose sender
    stopped (for example because the backend restarted)."""
    while True:
        await asyncio.sleep(60)
        try:
            with db() as conn:
                ids = [r[0] for r in conn.execute(
                    "SELECT id FROM orders WHERE email_wanted AND email_gave_up_at IS NULL "
                    "AND next_email_at <= now() ORDER BY id LIMIT 20").fetchall()]
            for oid in ids:
                await deliver_now(oid)
        except Exception as e:
            log.error("email retry loop: %s", e)


_background: set = set()


def in_background(coro):
    task = asyncio.create_task(coro)
    _background.add(task)  # keeps a reference until it's done
    task.add_done_callback(_background.discard)


@asynccontextmanager
async def lifespan(_app):
    for _ in range(30):
        try:
            with db() as conn:
                for m in MIGRATIONS:
                    conn.execute(m)
            break
        except psycopg.OperationalError as e:
            log.warning("database not ready (%s), retrying", e)
            await asyncio.sleep(2)
    task = asyncio.create_task(retry_unsent())
    yield
    task.cancel()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


def problem(msg: str, status: int = 400):
    return JSONResponse({"ok": False, "error": msg}, status_code=status)


@app.exception_handler(RequestValidationError)
async def bad_request(_request, exc):
    return invalid(exc.errors())


CHOOSE = "Please choose pickup or delivery and how you'd like to pay."
EMPTY_CART = "Your cart looks empty. Please add something and try again."
CHANGED_RETRY = ("We already got an order from this checkout, and some details are different this time. To "
                 "change your order, please email orders@ashleylates.com instead of ordering again.")
TOO_LONG = {
    "name": "That name is too long. Please shorten it.",
    "address": "That address is too long. Please shorten it.",
    "notes": "Your notes are too long. Please shorten them.",
    "items": "There are too many different items in your cart. Please remove some and try again.",
}
# Most important first: only one problem is shown at a time.
FIELD_PROBLEMS = {
    "email": "Please check your email address.",
    "date": "Please choose a day for your order.",
    "name": "Please add your name.",
    "phone": "Please check your phone number.",
    "address": "Please check your delivery address.",
    "notes": "Please check your notes.",
    "method": CHOOSE,
    "pay": CHOOSE,
    "qty": "Please choose between 1 and 50 of each item.",
    "items": EMPTY_CART,
    "id": EMPTY_CART,
}


def invalid(errors):
    fields = {str(e["loc"][-1]): e["type"] for e in errors if e.get("loc")}
    for field, msg in FIELD_PROBLEMS.items():
        if field in fields:
            too_long = fields[field] in ("string_too_long", "too_long")
            return problem(TOO_LONG.get(field, msg) if too_long else msg)
    return problem("Something went wrong with your order. Please refresh the page and try again.")


@app.get("/api/healthz")
def healthz():
    if ORDERS_ENABLED and not EMAIL_DRY_RUN and SMTP_TOKEN in ("", SMTP_TOKEN_PLACEHOLDER):
        return JSONResponse({"ok": False, "error": "SMTP_TOKEN is missing or still the placeholder. "
                             "Add the Proton token, or set ORDERS_ENABLED=0."}, status_code=503)
    try:
        with db() as conn:
            conn.execute("SELECT 1 FROM orders LIMIT 1")
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"database: {e}"}, status_code=503)
    return {"ok": True, "orders_enabled": ORDERS_ENABLED}


class Line(BaseModel):
    id: str = Field(max_length=80)
    size: str = Field(default="", max_length=80)
    qty: int = Field(ge=1, le=50)


class OrderIn(BaseModel):
    # Made by the browser once per checkout and sent again on retries, so a retry can't save twice.
    order_key: str = Field(min_length=16, max_length=100, pattern=r"^[A-Za-z0-9_-]+$")
    name: str = Field(min_length=1, max_length=120)
    email: str = Field(max_length=200)
    phone: str = Field(default="", max_length=40)
    method: str = Field(max_length=80)
    address: str = Field(default="", max_length=500)
    pay: str = Field(max_length=80)
    date: date
    notes: str = Field(default="", max_length=2000)
    items: list[Line] = Field(min_length=1, max_length=30)
    # The total the customer saw. If the menu's prices give a different one, nothing is saved.
    total_cents: int = Field(ge=0)
    # Hidden spam trap: people never see it, bots fill it in. Not saved.
    trap: str = Field(default="", max_length=500)


_recent: dict[str, deque] = defaultdict(deque)


def too_many(ip: str, limit: int = 5, window: float = 600) -> bool:
    now, q = time.monotonic(), _recent[ip]
    while q and now - q[0] > window:
        q.popleft()
    if len(q) >= limit:
        return True
    q.append(now)
    return False


def clean_email(text: str) -> str | None:
    """The address with a lowercase domain, or None if it isn't one plain address."""
    text = text.strip()
    if not EMAIL_RE.fullmatch(text):
        return None
    local, domain = text.split("@")
    return f"{local}@{domain.lower()}"


def already_saved(conn, order: OrderIn):
    """The answer for a cleaned-up order whose order_key is already saved, or None if it isn't. A retry
    must match everything that was saved: otherwise the customer would think their change went through."""
    row = conn.execute(
        "SELECT id, name, email, phone, method, address, day, pay, notes, items, total_cents "
        "FROM orders WHERE order_key = %s", (order.order_key,)).fetchone()
    if row is None:
        return None
    order_id, name, email, phone, method, address, day, pay, notes, items, total = row
    # Saving drops a size sent for an item that has none, so that's no difference here either.
    no_sizes = {l["id"] for l in items if not l["size"]}
    saved = (name, email.lower(), phone, method, address, day, pay, notes, total,
             sorted((l["id"], l["size"], l["qty"]) for l in items))
    sent = (order.name, order.email.lower(), order.phone, order.method, order.address, order.date,
            order.pay, order.notes, order.total_cents,
            sorted((l.id, "" if l.id in no_sizes else l.size, l.qty) for l in order.items))
    if sent != saved:
        log.info("order refused: a retry had different details")
        return problem(CHANGED_RETRY, 409)
    return {"ok": True, "number": f"CC-{1000 + order_id}", "total_cents": total}


@app.post("/api/orders")
async def place_order(request: Request):
    if not ORDERS_ENABLED:  # before reading anything, so nothing is checked or saved
        return problem(CLOSED, 503)
    try:
        order = OrderIn.model_validate(await request.json())
    except ValidationError as e:
        return invalid(e.errors())
    except ValueError:
        return problem("Something went wrong with your order. Please refresh the page and try again.")
    if order.trap:
        # Visible, so a real customer whose browser filled it in by mistake isn't told it worked.
        log.info("order refused by the spam trap")
        return problem("Sorry, your order couldn't be placed. Please refresh the page and try again.")
    # Cleaned up once, here, so saving an order and checking a retry use the same details.
    order.name, order.email = " ".join(order.name.split()), clean_email(order.email) or ""
    order.phone, order.notes = order.phone.strip(), order.notes.strip()
    order.address = order.address.strip() if order.method == "Local delivery" else ""
    if not order.name:
        return problem(FIELD_PROBLEMS["name"])
    if not order.email:
        return problem(FIELD_PROBLEMS["email"])
    if order.method not in METHODS or order.pay not in PAYS:
        return problem(CHOOSE)
    if order.method == "Local delivery" and not order.address:
        return problem("Please add your delivery address.")
    with db() as conn:  # before reading the menu, so a retry is answered even if that's down or changed
        if (answer := already_saved(conn, order)):
            return answer
    try:
        menu, blocked, rules = await site_rules()
    except Exception as e:
        log.error("could not read the menu: %s", e)
        return problem("Sorry, ordering is having a hiccup. Please try again in a minute.", 503)

    msg = day_problem(order.date, datetime.now(TZ).date(), blocked, rules)
    if msg:
        return problem(msg)

    lines, total = [], 0
    for l in order.items:
        item = menu.get(l.id)
        if item is None:
            return problem("Something in your cart is no longer on the menu. Please remove it and try again.")
        if item.sizes:
            if l.size not in item.sizes:
                return problem(f"Please pick a size for {item.name}.")
            price = item.sizes[l.size]
        else:
            price, l.size = item.price_cents, ""
        if price is None:
            return problem(f"{item.name} doesn't have a price yet.")
        total += price * l.qty
        lines.append({"id": l.id, "name": item.name, "size": l.size, "qty": l.qty,
                      "price_cents": price, "line_cents": price * l.qty})

    if total != order.total_cents:
        log.info("order refused: cart total %s, menu total %s", money(order.total_cents), money(total))
        return problem(PRICES_CHANGED, 409)

    ip = (request.headers.get("x-forwarded-for") or (request.client.host if request.client else "")).split(",")[0].strip()
    if too_many(ip):
        return problem("Too many orders at once. Please wait a few minutes and try again.", 429)
    with db() as conn:
        row = conn.execute(
            "INSERT INTO orders (order_key, name, email, phone, method, address, day, pay, notes, "
            "items, total_cents, email_wanted, next_email_at) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s, true, now()) "
            "ON CONFLICT (order_key) DO NOTHING RETURNING id",
            (order.order_key, order.name, order.email, order.phone, order.method, order.address,
             order.date, order.pay, order.notes, json.dumps(lines), total)).fetchone()
        if row is None:  # the same order arrived twice at once
            return already_saved(conn, order)
    number = f"CC-{1000 + row[0]}"
    log.info("order %s saved, total %s", number, money(total))
    in_background(deliver_now(row[0]))  # answer the customer now, email right after
    return {"ok": True, "number": number, "total_cents": total}
