import asyncio
import logging
import smtplib
import time

import pytest
from fastapi.testclient import TestClient

from cozy import main

SECRET = "super-secret-token"


@pytest.fixture(autouse=True)
def live_mail(monkeypatch):
    """Real sending is on, with a fresh state and a clock the test can move."""
    monkeypatch.setattr(main, "EMAIL_DRY_RUN", False)
    monkeypatch.setattr(main, "SMTP_TOKEN", SECRET)
    monkeypatch.setattr(main, "_mail", main.MailState())
    clock = [100.0]
    monkeypatch.setattr(main, "clock", lambda: clock[0])
    return clock


def fake_smtp(monkeypatch, login_error=None, quit_error=None):
    """Replaces the connection to Proton. Returns the list of logins and messages it saw."""
    seen = []

    class FakeSMTP:
        def __init__(self, *_, **__):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_):
            if quit_error:
                raise quit_error
            return False

        def starttls(self, context):
            pass

        def login(self, *_):
            seen.append("login")
            if login_error:
                raise login_error

        def send_message(self, _msg):
            seen.append("message")

    monkeypatch.setattr(main.smtplib, "SMTP", FakeSMTP)
    return seen


def rejected():
    return smtplib.SMTPAuthenticationError(535, f"bad token {SECRET}".encode())


def check():
    asyncio.run(main.check_email())


def test_not_ready_until_a_login_worked(monkeypatch):
    seen = fake_smtp(monkeypatch)
    assert not main.email_ready() and main.email_health()["email"] == "checking"
    check()
    assert main.email_ready() and main.email_health()["email"] == "ok"
    assert seen == ["login"]  # a check never sends a message


def test_reading_the_health_never_logs_in(monkeypatch):
    seen = fake_smtp(monkeypatch)
    check()
    for _ in range(50):
        main.email_ready()
        main.email_health()
    assert seen == ["login"]


def test_revoked_token_stops_new_orders_without_leaking_anything(monkeypatch, caplog):
    fake_smtp(monkeypatch)
    check()
    fake_smtp(monkeypatch, rejected())
    with caplog.at_level(logging.INFO, logger="cozy"):
        check()
    assert not main.email_ready() and main.email_health()["email"] == "rejected"
    assert "rejected" in caplog.text and "535" in caplog.text
    assert SECRET not in caplog.text + str(main.email_health())


def test_a_send_that_is_refused_a_login_shows_up_at_once(monkeypatch):
    fake_smtp(monkeypatch)
    check()
    fake_smtp(monkeypatch, rejected())
    with pytest.raises(smtplib.SMTPAuthenticationError):
        asyncio.run(main.send({"To": "x", "Subject": "y"}))
    assert not main.email_ready()


def test_temporary_login_failure_is_not_a_revoked_token(monkeypatch):
    fake_smtp(monkeypatch, smtplib.SMTPAuthenticationError(454, b"try later"))
    check()
    assert main.email_health()["email"] == "unreachable" and not main.email_ready()


def test_short_outage_after_a_good_login_keeps_orders_open(monkeypatch, live_mail):
    fake_smtp(monkeypatch)
    check()
    fake_smtp(monkeypatch, ConnectionRefusedError())
    live_mail[0] += 60
    check()
    assert main.email_health()["email"] == "unreachable" and main.email_ready()
    live_mail[0] += main.EMAIL_GRACE
    assert not main.email_ready()


def test_check_is_bounded(monkeypatch):
    monkeypatch.setattr(main, "EMAIL_CHECK_TIMEOUT", 0.05)
    monkeypatch.setattr(main, "smtp_check", lambda: time.sleep(0.5))

    async def timed():
        start = time.monotonic()
        await main.check_email()
        return time.monotonic() - start

    assert asyncio.run(timed()) < 0.4
    assert main.email_health()["email"] == "unreachable"


def test_checks_are_spaced_out(monkeypatch, live_mail):
    assert main.email_check_due()
    fake_smtp(monkeypatch)
    check()
    assert not main.email_check_due()
    live_mail[0] += main.EMAIL_CHECK_EVERY["ok"]
    assert main.email_check_due()


@pytest.mark.parametrize("token", ["", main.SMTP_TOKEN_PLACEHOLDER])
def test_no_token_means_no_login(monkeypatch, token):
    monkeypatch.setattr(main, "SMTP_TOKEN", token)
    seen = fake_smtp(monkeypatch)
    check()
    assert seen == [] and not main.email_ready()
    assert main.email_health()["email"] == "not set up"


def test_dry_run_is_ready_without_logging_in(monkeypatch):
    monkeypatch.setattr(main, "EMAIL_DRY_RUN", True)
    seen = fake_smtp(monkeypatch)
    check()
    assert seen == [] and main.email_ready() and main.email_health()["email"] == "dry run"


def test_dry_run_leaves_failed_emails_alone(monkeypatch):
    """Otherwise it would mark real unsent emails as sent."""
    monkeypatch.setattr(main, "EMAIL_DRY_RUN", True)

    def no_database():
        raise AssertionError("dry run looked for failed emails")

    monkeypatch.setattr(main, "db", no_database)
    asyncio.run(main.retry_due())


def test_a_bad_goodbye_after_sending_is_not_a_failure(monkeypatch):
    seen = fake_smtp(monkeypatch, quit_error=smtplib.SMTPResponseException(421, b"closing"))
    asyncio.run(main.send({"To": "x", "Subject": "y"}))
    assert seen == ["login", "message"]


def test_errors_are_described_without_their_text():
    refused = smtplib.SMTPRecipientsRefused({"jane@example.com": (550, b"no such user jane")})
    assert main.describe(rejected()) == "SMTPAuthenticationError (535)"
    assert main.describe(refused) == "SMTPRecipientsRefused (550)"
    assert main.describe(TimeoutError("host secret")) == "TimeoutError"


# ---- GET /api/healthz ----
class WorkingDatabase:
    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def execute(self, *_):
        pass


@pytest.fixture
def health(monkeypatch):
    monkeypatch.setattr(main, "ORDERS_ENABLED", True)
    monkeypatch.setattr(main, "db", WorkingDatabase)
    return lambda: TestClient(main.app).get("/api/healthz")


def test_endpoint_follows_the_mail_login(monkeypatch, health):
    fake_smtp(monkeypatch)
    r = health()
    assert r.status_code == 503 and r.json()["email"] == "checking"
    check()
    r = health()
    assert r.status_code == 200
    assert r.json() == {"ok": True, "orders_enabled": True, "email": "ok", "owner_emails_overdue": False}
    seen = fake_smtp(monkeypatch, rejected())
    check()
    r = health()
    assert r.status_code == 503 and r.json()["ok"] is False and r.json()["email"] == "rejected"
    assert SECRET not in r.text and "535" not in r.text and "@" not in r.text
    assert seen == ["login"]  # from check(), not from the request


def test_endpoint_passes_with_a_bad_login_while_ordering_is_off(monkeypatch, health):
    monkeypatch.setattr(main, "ORDERS_ENABLED", False)
    monkeypatch.setattr(main, "_mail", main.MailState(login="rejected"))
    r = health()
    assert r.status_code == 200 and r.json()["email"] == "rejected"


def test_overdue_emails_are_reported_without_failing_the_endpoint(monkeypatch, health):
    monkeypatch.setattr(main, "_mail", main.MailState(login="ok", overdue=3))
    r = health()
    assert r.status_code == 200 and r.json()["owner_emails_overdue"] is True


def test_endpoint_hides_database_details(monkeypatch, health):
    def no_database():
        raise RuntimeError(f"connection failed for user cozycrumb {SECRET}")

    monkeypatch.setattr(main, "_mail", main.MailState(login="ok"))
    monkeypatch.setattr(main, "db", no_database)
    r = health()
    assert r.status_code == 503 and r.json()["error"] == "database: RuntimeError"
    assert SECRET not in r.text and "cozycrumb" not in r.text
