import asyncio

from cozy import main


def test_menu_loads_on_a_freshly_booted_server(monkeypatch):
    """The monotonic clock starts at boot, so it can be under a minute when the server starts."""
    monkeypatch.setattr(main.time, "monotonic", lambda: 5.0)
    monkeypatch.setattr(main, "_site_cache", {})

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
            if url.endswith("index.html"):
                return Resp('<article class="item" data-id="loaf" data-name="Loaf" data-price="10"></article>')
            return Resp("window.BLOCKED_DAYS = ['2027-01-08'];")

    monkeypatch.setattr(main.httpx, "AsyncClient", Client)
    menu, blocked = asyncio.run(main.site_rules())
    assert menu["loaf"].price == 10 and len(blocked) == 1
