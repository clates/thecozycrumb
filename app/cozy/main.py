"""The Cozy Crumb order backend.

POST /api/orders  saves an order, emails it to Ashley and emails the customer a copy.
GET  /api/healthz 200 only when the database works and email is set up.

Settings (environment variables, kept in /srv/thecozycrumb/.env on the server, never in this repo):
  DATABASE_URL        postgresql://...
  RESEND_API_KEY      key from resend.com (or EMAIL_DRY_RUN=1 to only log emails, for CI and testing)
  ORDER_EMAIL_TO      where new orders go (default orders@ashleylates.com)
  ORDER_EMAIL_FROM    sender (default "The Cozy Crumb <orders@ashleylates.com>")
  CUSTOMER_EMAILS     1 (default) sends customers a copy of their order, 0 turns that off
  SITE_URL            where to read prices and blocked days (default http://web:8080, the website container)
"""

import asyncio
import json
import logging
import os
import re
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from datetime import date, datetime
from typing import Literal
from zoneinfo import ZoneInfo

import httpx
import psycopg
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from . import emails
from .menu import day_problem, parse_blocked_days, parse_menu

log = logging.getLogger("cozy")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

DATABASE_URL = os.environ.get("DATABASE_URL", "")
RESEND_API_KEY = os.environ.get("RESEND_API_KEY", "")
EMAIL_DRY_RUN = os.environ.get("EMAIL_DRY_RUN") == "1"
ORDER_EMAIL_TO = os.environ.get("ORDER_EMAIL_TO", "orders@ashleylates.com")
ORDER_EMAIL_FROM = os.environ.get("ORDER_EMAIL_FROM", "The Cozy Crumb <orders@ashleylates.com>")
CUSTOMER_EMAILS = os.environ.get("CUSTOMER_EMAILS", "1") == "1"
SITE_URL = os.environ.get("SITE_URL", "http://web:8080").rstrip("/")
TZ = ZoneInfo("America/New_York")

MIGRATIONS = [
    """CREATE TABLE IF NOT EXISTS orders (
        id serial PRIMARY KEY,
        created_at timestamptz NOT NULL DEFAULT now(),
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
        total_cents integer NOT NULL,
        send_customer boolean NOT NULL,
        owner_emailed_at timestamptz,
        customer_emailed_at timestamptz,
        email_attempts integer NOT NULL DEFAULT 0,
        last_email_error text
    )""",
]

METHODS = ("Porch pickup in Herndon", "Local delivery")
PAYS = ("Venmo", "Cash at pickup/delivery")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def db():
    return psycopg.connect(DATABASE_URL, autocommit=True, connect_timeout=5)


# ---- Prices and blocked days, read from the website (cached for a minute) ----
_site_cache: dict = {}


async def site_rules():
    # "at" starts missing rather than 0: the monotonic clock counts from boot, so a server that
    # started less than a minute ago would otherwise never load the menu.
    if "at" not in _site_cache or time.monotonic() - _site_cache["at"] > 60:
        async with httpx.AsyncClient(timeout=5) as c:
            html = (await c.get(f"{SITE_URL}/index.html")).raise_for_status().text
            js = (await c.get(f"{SITE_URL}/blocked-days.js")).raise_for_status().text
        menu = parse_menu(html)
        if not menu:
            raise RuntimeError("no menu items found on the website")
        _site_cache.update(at=time.monotonic(), menu=menu, blocked=parse_blocked_days(js))
    return _site_cache["menu"], _site_cache["blocked"]


# ---- Email ----
async def send_email(to: str, subject: str, html: str, text: str, reply_to: str, key: str):
    if EMAIL_DRY_RUN:
        log.info("dry run email to=%s subject=%s", to, subject)
        return
    async with httpx.AsyncClient(timeout=15) as c:
        r = await c.post(
            "https://api.resend.com/emails",
            headers={"Authorization": f"Bearer {RESEND_API_KEY}", "Idempotency-Key": key},
            json={"from": ORDER_EMAIL_FROM, "to": [to], "subject": subject, "html": html,
                  "text": text, "reply_to": reply_to})
        if r.status_code >= 300:
            raise RuntimeError(f"Resend {r.status_code}: {r.text[:300]}")


def order_from_row(row) -> dict:
    (oid, name, email, phone, method, address, day, pay, notes, items, total_cents,
     send_customer, owner_at, customer_at) = row
    return dict(id=oid, number=f"CC-{1000 + oid}", name=name, email=email, phone=phone,
                method=method, address=address, day=day, pay=pay, notes=notes, items=items,
                total_cents=total_cents, send_customer=send_customer, owner_at=owner_at,
                customer_at=customer_at)


ROW = ("id, name, email, phone, method, address, day, pay, notes, items, total_cents, "
       "send_customer, owner_emailed_at, customer_emailed_at")


async def deliver(o: dict):
    """Sends whichever of the two emails hasn't gone out yet. Safe to call again."""
    try:
        if o["owner_at"] is None:
            await send_email(ORDER_EMAIL_TO, emails.subject(o, True), emails.body_html(o, True),
                             emails.body_text(o, True), o["email"], f"order-{o['id']}-owner")
            with db() as conn:
                conn.execute("UPDATE orders SET owner_emailed_at = now() WHERE id = %s", (o["id"],))
        if o["send_customer"] and o["customer_at"] is None:
            await send_email(o["email"], emails.subject(o, False), emails.body_html(o, False),
                             emails.body_text(o, False), ORDER_EMAIL_TO, f"order-{o['id']}-customer")
            with db() as conn:
                conn.execute("UPDATE orders SET customer_emailed_at = now() WHERE id = %s", (o["id"],))
    except Exception as e:  # kept for the retry loop
        log.error("email for %s failed: %s", o["number"], e)
        with db() as conn:
            conn.execute("UPDATE orders SET email_attempts = email_attempts + 1, last_email_error = %s "
                         "WHERE id = %s", (str(e)[:500], o["id"]))


async def retry_unsent():
    """Every minute, retries emails that failed (for example if Resend was down)."""
    while True:
        await asyncio.sleep(60)
        try:
            with db() as conn:
                rows = conn.execute(
                    f"SELECT {ROW} FROM orders WHERE email_attempts <= 30 AND created_at < now() - interval '1 minute' AND "
                    "(owner_emailed_at IS NULL OR (send_customer AND customer_emailed_at IS NULL)) "
                    "ORDER BY id LIMIT 20").fetchall()
            for row in rows:
                await deliver(order_from_row(row))
        except Exception as e:
            log.error("retry loop: %s", e)


@asynccontextmanager
async def lifespan(_app):
    for attempt in range(30):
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


@app.exception_handler(RequestValidationError)
async def bad_request(_request, exc):
    fields = {str(e["loc"][-1]) for e in exc.errors() if e.get("loc")}
    if "email" in fields:
        return problem("Please check your email address.")
    if "date" in fields:
        return problem("Please choose a day for your order.")
    if "name" in fields:
        return problem("Please add your name.")
    if fields & {"items", "qty", "id"}:
        return problem("Your cart looks empty. Please add something and try again.")
    return problem("Please check your order details and try again.")


@app.get("/api/healthz")
def healthz():
    if not (RESEND_API_KEY or EMAIL_DRY_RUN):
        return JSONResponse({"ok": False, "error": "RESEND_API_KEY is not set"}, status_code=503)
    try:
        with db() as conn:
            conn.execute("SELECT 1 FROM orders LIMIT 1")
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"database: {e}"}, status_code=503)
    return {"ok": True}


class Line(BaseModel):
    id: str = Field(max_length=80)
    size: str = Field(default="", max_length=80)
    qty: int = Field(ge=1, le=50)


class OrderIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    email: str = Field(max_length=200)
    phone: str = Field(default="", max_length=40)
    method: Literal[METHODS]
    address: str = Field(default="", max_length=500)
    pay: Literal[PAYS]
    date: date
    notes: str = Field(default="", max_length=2000)
    items: list[Line] = Field(min_length=1, max_length=30)
    website: str = ""  # hidden spam trap: people never see it, bots fill it in


_recent: dict[str, deque] = defaultdict(deque)


def too_many(ip: str, limit: int = 5, window: float = 600) -> bool:
    now, q = time.monotonic(), _recent[ip]
    while q and now - q[0] > window:
        q.popleft()
    if len(q) >= limit:
        return True
    q.append(now)
    return False


def problem(msg: str, status: int = 400):
    return JSONResponse({"ok": False, "error": msg}, status_code=status)


@app.post("/api/orders")
async def place_order(order: OrderIn, request: Request):
    if order.website:
        return {"ok": True, "number": "CC-0000"}
    name, email = order.name.strip(), order.email.strip()
    if not name:
        return problem("Please add your name.")
    if not EMAIL_RE.match(email):
        return problem("Please check your email address.")
    if order.method == "Local delivery" and not order.address.strip():
        return problem("Please add your delivery address.")
    try:
        menu, blocked = await site_rules()
    except Exception as e:
        log.error("could not read the menu: %s", e)
        return problem("Sorry, ordering is having a hiccup. Please try again in a minute.", 503)
    msg = day_problem(order.date, datetime.now(TZ).date(), blocked)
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
            price, l.size = item.price, ""
        if price is None:
            return problem(f"{item.name} doesn't have a price yet.")
        line_cents = price * 100 * l.qty
        total += line_cents
        lines.append({"id": l.id, "name": item.name, "size": l.size, "qty": l.qty,
                      "price_cents": price * 100, "line_cents": line_cents})

    ip = (request.headers.get("x-forwarded-for") or (request.client.host if request.client else "")).split(",")[0].strip()
    if too_many(ip):
        return problem("Too many orders at once. Please wait a few minutes and try again.", 429)
    with db() as conn:
        row = conn.execute(
            f"INSERT INTO orders (name, email, phone, method, address, day, pay, notes, items, "
            f"total_cents, send_customer) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING {ROW}",
            (name, email, order.phone.strip(), order.method,
             order.address.strip() if order.method == "Local delivery" else "", order.date, order.pay,
             order.notes.strip(), json.dumps(lines), total, CUSTOMER_EMAILS)).fetchone()
    o = order_from_row(row)
    log.info("order %s saved, total %s", o["number"], emails.money(total))
    await deliver(o)
    return {"ok": True, "number": o["number"], "total": total / 100}
