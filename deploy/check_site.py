#!/usr/bin/env python3
"""Check a running copy of the site: python3 deploy/check_site.py http://localhost:8080

Every page must match this folder, every local file a page or stylesheet uses must load, and
internal files must not be public.
"""

import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PRIVATE = ["CLAUDE.md", "CNAME", "_config.yml", "Dockerfile", "docs/how-it-works.md",
           "deploy/deploy.sh", "deploy/check_orders.py", "deploy/backup.sh", ".gitignore", ".git/config", "app/cozy/main.py"]  # fmt: skip


class Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.found = set()

    def handle_starttag(self, tag, attrs):
        self.found |= {v for k, v in attrs if k in ("src", "href") and v}


def get(base, path):
    url = f"{base}/{urllib.parse.quote(path, safe='/%')}"
    try:
        with urllib.request.urlopen(url, timeout=10) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, b""


def main(base):
    problems, wanted = [], set()
    pages = sorted(ROOT.glob("*.html"))
    for f in pages + sorted(ROOT.glob("*.css")):
        wanted.add(f.name)
        text = f.read_text(encoding="utf-8")
        if f.suffix == ".html":
            parser = Links()
            parser.feed(text)
            links = parser.found
        else:
            links = set(re.findall(r"url\(\s*['\"]?([^'\")]+)", text))
        for link in links:
            u = urllib.parse.urlsplit(link)
            if not u.scheme and not u.netloc and u.path.strip("/"):
                wanted.add(urllib.parse.unquote(u.path).lstrip("/"))

    for path in sorted(wanted):
        status, body = get(base, path)
        local = ROOT / path
        if status != 200:
            problems.append(f"{path}: expected 200, got {status}")
        elif local.is_file() and body != local.read_bytes():
            problems.append(f"{path}: served copy differs from this folder")
    if get(base, "")[1] != (ROOT / "index.html").read_bytes():
        problems.append("/: does not serve index.html")
    for path in PRIVATE:
        status, _ = get(base, path)
        if status != 404:
            problems.append(f"{path}: must not be public, got {status}")

    for p in problems:
        print("PROBLEM", p)
    print(f"checked {len(wanted)} files and {len(PRIVATE)} private paths: {len(problems)} problems")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1].rstrip("/")))
