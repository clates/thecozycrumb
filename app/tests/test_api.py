import asyncio

from fastapi.testclient import TestClient

from cozy import main

ORDER = {"order_key": "test-key-0123456789", "name": "Jane", "email": "jane@example.com",
         "method": "Porch pickup in Herndon", "pay": "Venmo", "date": "2030-01-02",
         "items": [{"id": "loaf", "qty": 1}], "total_cents": 1000}


def client():
    return TestClient(main.app)  # without `with`, so it doesn't need a database


def test_orders_are_refused_while_ordering_is_off(monkeypatch):
    monkeypatch.setattr(main, "ORDERS_ENABLED", False)
    for body in (ORDER, {}):
        r = client().post("/api/orders", json=body)
        assert r.status_code == 503 and r.json()["ok"] is False


def test_health_check_needs_a_real_token_while_ordering_is_on(monkeypatch):
    monkeypatch.setattr(main, "ORDERS_ENABLED", True)
    monkeypatch.setattr(main, "EMAIL_DRY_RUN", False)
    for token in ("", main.SMTP_TOKEN_PLACEHOLDER):
        monkeypatch.setattr(main, "SMTP_TOKEN", token)
        r = client().get("/api/healthz")
        assert r.status_code == 503 and "SMTP_TOKEN" in r.json()["error"]


def test_retry_waits_grow_and_stop_at_six_hours():
    waits = [main.retry_delay_minutes(n) for n in range(1, 13)]
    assert waits[:4] == [1, 2, 4, 8] and waits == sorted(waits) and max(waits) == 360


def test_spam_trap_shows_an_error(monkeypatch):
    monkeypatch.setattr(main, "ORDERS_ENABLED", True)
    r = client().post("/api/orders", json={**ORDER, "trap": "http://spam.example"})
    assert r.status_code == 400 and "couldn't be placed" in r.json()["error"]


def test_menu_loads_on_a_freshly_booted_server(monkeypatch):
    """The monotonic clock starts at boot, so it can be under a minute when the server starts."""
    monkeypatch.setattr(main.time, "monotonic", lambda: 5.0)
    monkeypatch.setattr(main, "_site_cache", {})
    pages = {
        "index.html": '<article class="item" data-id="loaf" data-name="Loaf" data-price="10"></article>',
        "blocked-days.js": "window.BLOCKED_DAYS = ['2027-01-08'];",
        "script.js": "var LEAD_DAYS = 3;\nvar MONTHS_AHEAD = 4;",
    }

    class Resp:
        def __init__(self, text):
            self.text = text

        def raise_for_status(self):
            return self

    class Client:
        def __init__(self, **_):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

        async def get(self, url):
            return Resp(pages[url.rsplit("/", 1)[1]])

    monkeypatch.setattr(main.httpx, "AsyncClient", Client)
    menu, blocked, rules = asyncio.run(main.site_rules())
    assert menu["loaf"].price_cents == 1000 and len(blocked) == 1
    assert (rules.lead_days, rules.months_ahead) == (3, 4)


def test_bad_requests_get_a_friendly_error(monkeypatch):
    monkeypatch.setattr(main, "ORDERS_ENABLED", True)
    c = client()
    assert c.post("/api/orders", content=b"not json").json()["error"].startswith("Something went wrong")
    assert "email" in c.post("/api/orders", json={**ORDER, "email": 5}).json()["error"]
    assert "empty" in c.post("/api/orders", json={**ORDER, "items": []}).json()["error"]
