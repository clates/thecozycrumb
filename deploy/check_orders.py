#!/usr/bin/env python3
"""Place test orders on a running copy that has EMAIL_DRY_RUN=1 (CI only,
never the live site): python3 deploy/check_orders.py http://localhost:8080
"""

import json
import re
import sys
import urllib.error
import urllib.request
import uuid
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def post(base, body):
    req = urllib.request.Request(f"{base}/api/orders", json.dumps(body).encode(),
                                 {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        return e.code, json.load(e)


def main(base):
    html = (ROOT / "index.html").read_text(encoding="utf-8")
    blocked = set(re.findall(r"\d{4}-\d{2}-\d{2}", (ROOT / "blocked-days.js").read_text()))
    m = re.search(r'class="item" data-id="([^"]+)"[^>]*data-price="([^"]+)"', html)
    item, cents = m.group(1), round(float(m.group(2)) * 100)
    day = date.today() + timedelta(days=5)
    while day.isoformat() in blocked:
        day += timedelta(days=1)

    def order(**kw):
        return {"order_key": uuid.uuid4().hex, "name": "CI Test", "email": "ci@example.com",
                "method": "Porch pickup in Herndon", "pay": "Venmo", "date": day.isoformat(),
                "items": [{"id": item, "qty": 2}], "total_cents": 2 * cents, **kw}

    good = order()
    checks = [
        ("a good order is saved", good, 200),
        ("an unknown item is refused", order(items=[{"id": "nope", "qty": 1}]), 400),
        ("a day that's too soon is refused", order(date=date.today().isoformat()), 400),
        ("a bad email is refused", order(email="not-an-email"), 400),
        ("delivery needs an address", order(method="Local delivery"), 400),
        ("an unknown payment choice is refused", order(pay="Bitcoin"), 400),
        ("the spam trap shows an error", order(trap="http://spam.example"), 400),
        ("a cart total that doesn't match the menu is refused", order(total_cents=2 * cents - 100), 409),
    ]
    problems, first = 0, None
    for what, body, want in checks:
        status, res = post(base, body)
        ok = status == want and (res.get("ok") is (want == 200))
        if want == 200 and ok:
            ok = bool(re.fullmatch(r"CC-\d+", res.get("number", ""))) and res.get("total_cents", 0) > 0
            first = res
        print("ok     " if ok else "PROBLEM", what, status, res)
        problems += not ok

    status, res = post(base, good)
    ok = status == 200 and first is not None and res.get("number") == first.get("number")
    print("ok     " if ok else "PROBLEM", "sending the same order again doesn't save it twice", status, res)
    problems += not ok

    print(f"{len(checks) + 1} order checks: {problems} problems")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1].rstrip("/")))
