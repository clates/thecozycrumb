"""Order emails against a real PostgreSQL. Skipped unless TEST_DATABASE_URL is set.

Every test works in its own new schema and drops it afterwards, so existing tables aren't touched.
"""

import asyncio
import os
import smtplib
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from cozy import main

URL = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="TEST_DATABASE_URL is not set")


@pytest.fixture(autouse=True)
def database(monkeypatch):
    schema = f"test_{uuid.uuid4().hex}"
    with psycopg.connect(URL, autocommit=True) as conn:
        conn.execute(f"CREATE SCHEMA {schema}")
    monkeypatch.setattr(main, "DATABASE_URL", make_conninfo(URL, options=f"-csearch_path={schema}"))
    monkeypatch.setattr(main, "EMAIL_DRY_RUN", False)
    monkeypatch.setattr(main, "SMTP_TOKEN", "test-token")
    monkeypatch.setattr(main, "_mail", main.MailState())
    try:
        with main.db() as conn:
            for m in main.MIGRATIONS:
                conn.execute(m)
        yield
    finally:
        with psycopg.connect(URL, autocommit=True) as conn:
            conn.execute(f"DROP SCHEMA {schema} CASCADE")


def sql(query, *args):
    with main.db() as conn:
        cur = conn.execute(query, args)
        return cur.fetchall() if cur.description else None


def add_order(email="jane@example.com") -> int:
    return sql("INSERT INTO orders (order_key, name, email, method, day, pay, items, total_cents, "
               "email_wanted, next_email_at) VALUES (%s, 'Jane', %s, 'Porch pickup in Herndon', "
               "'2030-01-02', 'Venmo', '[]', 1000, true, now()) RETURNING id", uuid.uuid4().hex, email)[0][0]


def deliver(order_id):
    asyncio.run(main.deliver_now(order_id))


def deliver_together(ids):
    """Each order in its own thread and event loop, like separate backend processes."""
    with ThreadPoolExecutor(len(ids)) as pool:
        list(pool.map(deliver, ids))


def customer_mail(monkeypatch, on_send=lambda: None):
    """Replaces SMTP. Returns the customer addresses mailed; on_send runs during each of those."""
    sent = []

    def fake(msg):
        if msg["To"] != main.SMTP_USERNAME:
            on_send()
            sent.append(msg["To"])

    monkeypatch.setattr(main, "smtp_send", fake)
    return sent


def fail_with(error):
    def on_send():
        raise error
    return on_send


@pytest.mark.parametrize("limit, address", [("PER_DAY", "c{}@example.com"), ("PER_RECIPIENT", "Jane@example.com")])
def test_concurrent_sends_stay_within_the_limit(monkeypatch, limit, address):
    monkeypatch.setattr(main, "PER_DAY", 100)
    monkeypatch.setattr(main, "PER_RECIPIENT", 100)
    monkeypatch.setattr(main, limit, 3)
    # The three allowed sends only finish once all three are under way. That can't happen if a
    # sender keeps its transaction (and so the lock) open while it talks to the mail server.
    together = threading.Barrier(3, timeout=20)
    sent = customer_mail(monkeypatch, together.wait)
    deliver_together([add_order(address.format(n)) for n in range(10)])
    assert len(sent) == 3
    assert sql("SELECT count(customer_emailed_at), count(customer_skipped), count(owner_emailed_at), "
               "count(last_email_error) FROM orders") == [(3, 7, 10, 0)]


def test_refused_email_gives_its_place_back(monkeypatch):
    monkeypatch.setattr(main, "PER_DAY", 1)
    refused = smtplib.SMTPRecipientsRefused({"jane@example.com": (550, b"no")})
    customer_mail(monkeypatch, fail_with(refused))
    first = add_order()
    deliver(first)
    assert sql("SELECT customer_reserved_at, email_attempts, last_email_error, next_email_at > now() "
               "FROM orders WHERE id = %s", first) == [(None, 1, "SMTPRecipientsRefused (550)", True)]
    sent = customer_mail(monkeypatch)
    deliver(add_order("sam@example.com"))
    assert sent == ["sam@example.com"]


def test_unclear_failure_keeps_its_place_and_the_retry_uses_it(monkeypatch):
    """The connection dropped, so the email may have gone out: it still counts."""
    monkeypatch.setattr(main, "PER_DAY", 1)
    customer_mail(monkeypatch, fail_with(smtplib.SMTPServerDisconnected("gone")))
    first, second = add_order(), add_order("sam@example.com")
    deliver(first)
    sent = customer_mail(monkeypatch)
    deliver(second)
    assert sent == []
    sql("UPDATE orders SET next_email_at = now() WHERE id = %s", first)
    asyncio.run(main.retry_due())
    assert sent == ["jane@example.com"]
    assert sql("SELECT next_email_at, last_email_error FROM orders WHERE id = %s", first) == [(None, None)]


def test_abandoned_place_expires_after_a_day(monkeypatch):
    monkeypatch.setattr(main, "PER_DAY", 1)
    sent = customer_mail(monkeypatch)
    stuck = add_order()
    sql("UPDATE orders SET next_email_at = NULL, customer_reserved_at = now() - interval '23 hours' WHERE id = %s", stuck)
    deliver(add_order("sam@example.com"))
    assert sent == []
    sql("UPDATE orders SET customer_reserved_at = now() - interval '25 hours' WHERE id = %s", stuck)
    deliver(add_order("ann@example.com"))
    assert sent == ["ann@example.com"]


def test_overdue_owner_email_is_reported_until_it_is_sent(monkeypatch, caplog):
    order_id = add_order()
    main.check_overdue()
    assert main.email_health()["owner_emails_overdue"] is False
    sql("UPDATE orders SET created_at = now() - interval '1 hour', email_gave_up_at = now()")
    main.check_overdue()
    main.check_overdue()
    assert main.email_health()["owner_emails_overdue"] is True
    assert caplog.text.count("overdue") == 1 and "jane" not in caplog.text.lower()
    sql("UPDATE orders SET owner_emailed_at = now() WHERE id = %s", order_id)
    main.check_overdue()
    assert main.email_health()["owner_emails_overdue"] is False


def test_dry_run_does_not_mark_failed_emails_as_sent(monkeypatch):
    add_order()
    monkeypatch.setattr(main, "EMAIL_DRY_RUN", True)
    asyncio.run(main.retry_due())
    assert sql("SELECT owner_emailed_at, customer_emailed_at FROM orders") == [(None, None)]
