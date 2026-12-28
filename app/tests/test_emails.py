import asyncio
from datetime import date

from cozy import emails, main

SPAM = "Click http://spam.example now"


def order(**kw):
    o = dict(id=1, number="CC-1001", name=SPAM, email="someone@example.com", phone=SPAM,
             method="Local delivery", address=SPAM, day=date(2027, 1, 2), pay="Venmo", notes=SPAM,
             total_cents=3450,
             items=[{"qty": 1, "name": "Loaf", "size": "", "line_cents": 1000},
                    {"qty": 1, "name": "Cookies", "size": "Dozen", "line_cents": 2450}])
    o.update(kw)
    return o


def test_customer_copy_has_nothing_the_customer_typed():
    msg = emails.build_message(order(), False, "orders@ashleylates.com", "orders@ashleylates.com", "ashleylates.com")
    whole = msg.as_string()
    assert "spam.example" not in whole and "Click" not in whole
    assert msg["To"] == "someone@example.com" and msg["Reply-To"] == "orders@ashleylates.com"
    assert msg["Subject"] == "We got your order! (CC-1001)"
    assert "$34.50" in emails.body_html(order(), False) and "1–2 hours" in emails.body_text(order(), False)


def test_ashleys_copy_has_everything():
    o = order(name="Jane <b>Doe</b>", notes="Nut-free please")
    msg = emails.build_message(o, True, "orders@ashleylates.com", "orders@ashleylates.com", "ashleylates.com")
    html = emails.body_html(o, True)
    assert msg["To"] == "orders@ashleylates.com" and msg["Reply-To"] == "someone@example.com"
    assert "Jane &lt;b&gt;Doe&lt;/b&gt;" in html and "<b>Doe" not in html and "Nut-free please" in html


def test_retried_email_keeps_its_message_id():
    a = emails.build_message(order(), True, "orders@ashleylates.com", "orders@ashleylates.com", "ashleylates.com")
    b = emails.build_message(order(), True, "orders@ashleylates.com", "orders@ashleylates.com", "ashleylates.com")
    c = emails.build_message(order(), False, "orders@ashleylates.com", "orders@ashleylates.com", "ashleylates.com")
    assert a["Message-ID"] == b["Message-ID"] == "<order-1-owner@ashleylates.com>"
    assert c["Message-ID"] != a["Message-ID"]


def test_cash_wording():
    text = emails.body_text(order(pay="Cash at pickup/delivery", method="Porch pickup in Herndon"), False)
    assert "cash at pickup" in text


def test_smtp_uses_starttls_with_certificate_checks(monkeypatch):
    seen = {}

    class FakeSMTP:
        def __init__(self, host, port, timeout):
            seen.update(host=host, port=port, timeout=timeout)

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def starttls(self, context):
            seen["verify"] = context.check_hostname and context.verify_mode == main.ssl.CERT_REQUIRED

        def login(self, user, token):
            seen["login"] = (user, token)

        def send_message(self, msg):
            seen["to"] = msg["To"]

    monkeypatch.setattr(main.smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(main, "EMAIL_DRY_RUN", False)
    monkeypatch.setattr(main, "SMTP_TOKEN", "test-token")
    msg = emails.build_message(order(), True, "orders@ashleylates.com", "orders@ashleylates.com", "ashleylates.com")
    asyncio.run(main.send(msg))
    assert seen == {"host": "smtp.protonmail.ch", "port": 587, "timeout": 30, "verify": True,
                    "login": ("orders@ashleylates.com", "test-token"), "to": "orders@ashleylates.com"}
