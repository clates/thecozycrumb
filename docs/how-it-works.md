# How the site is hosted (technical reference)

The Cozy Crumb runs as containers on the same server as agentic-curriculum and other sites. For how the
backend and database were added, and how to back them up, see [Add a backend and a database](add-a-backend.md).

```
merge to main -> check (build, start, check_site.py) -> push image -> deploy.sh on the server

visitor -> thecozycrumb.ashleylates.com -> Caddy (shared, HTTPS) -> cozycrumb-web:8080 (nginx)
                                                                      /api/ -> cozycrumb-backend:8080 -> db (Postgres)
```

## Files

| Path | What |
|---|---|
| `*.html`, `*.css`, `*.js`, `*.svg`, `images/` | The website. Nothing else is copied into the image |
| `Dockerfile`, `deploy/nginx.conf` | Serve those files on port 8080 as a non-root user, with `Cache-Control: no-cache` |
| `deploy/docker-compose.yml` | The containers. Fetched by `deploy.sh` for the commit being deployed |
| `deploy/deploy.sh` | Pulls and starts a commit's image, waits until it's healthy, otherwise restores the previous one |
| `deploy/check_site.py` | Checks a running copy: pages match, linked files load, internal files aren't public |
| `.github/workflows/site.yml` | Runs the above for pull requests (check only) and `main` (check and deploy) |
| `app/` | The order backend (FastAPI): `POST /api/orders` and `GET /api/healthz`. Settings are listed at the top of `app/cozy/main.py` |
| `deploy/check_orders.py` | Places test orders on a CI copy that has `ORDERS_ENABLED=1` and `EMAIL_DRY_RUN=1`. Never run it against the live site |
| `deploy/backup.sh` | Nightly database backup. Installed by hand on the server, see [step 7](add-a-backend.md#7-back-up-the-database) |

## Orders

The website still takes orders by email. The backend is live but **ordering is switched off**
(`ORDERS_ENABLED=0`): `POST /api/orders` returns a 503 and saves nothing. It can only be switched on
once order emails exist, which is a later change. Until then the health check fails if
`ORDERS_ENABLED=1` is set without `EMAIL_DRY_RUN=1`.

How an order is checked:
- The backend ignores prices from the browser. It reads, from the web container and cached for a
  minute: `index.html` (each `article.item`'s `data-id`, `data-price` and `size-<id>` radios, prices in
  dollars or dollars and cents), `blocked-days.js`, and `LEAD_DAYS` and `MONTHS_AHEAD` from `script.js`.
  So prices, closed days and the lead time are only ever changed on the website.
- The pickup and payment choices must match the form's radio values. `app/tests/test_rules.py` fails if
  they don't.
- Each order carries an `order_key` made by the browser. It's unique in the database, so a retry returns
  the order that was already saved.
- A hidden `trap` field catches bots. If it's filled in, the order is refused with an error.
- Order numbers are `CC-` plus 1000 + the row id. Amounts are stored in cents.
- Look at orders: `docker compose --env-file .deploy.env exec db psql -U cozycrumb -c "select id, created_at, name, day, total_cents from orders order by id desc limit 20"`.

## GitHub settings

| Name | Kind | Value |
|---|---|---|
| `DEPLOY_ENABLED` | variable | `true` turns deploys on |
| `DEPLOY_HOST` | secret | the server's address |
| `DEPLOY_SSH_KEY` | secret | private half of the deploy key, stored nowhere else |
| `DEPLOY_KNOWN_HOSTS` | secret | the server's SSH host key line |

`main` only accepts changes through a pull request. No approval or passing check is required to merge.
`.github/CODEOWNERS` requests Chris's review for hosting, backend and documentation changes. Images are stored
at `ghcr.io/clates/thecozycrumb`, tagged with the commit SHA.

## Server

| Path | What |
|---|---|
| `/srv/thecozycrumb/` | `docker-compose.yml`, `.deploy.env` (current image), `current_sha`, `.env` (backend settings and secrets, mode 600). Backups aren't installed yet: they will add `backup.sh` and `backups/` |
| `/srv/caddy/sites/thecozycrumb.caddy` | The site's address and where Caddy sends it |
| `/usr/local/sbin/thecozycrumb-deploy.sh` | Installed copy of `deploy/deploy.sh`, owned by root. CI can't update it |
| `/home/deploy/.ssh/authorized_keys` | Limits the deploy key to that script |

Caddy belongs to agentic-curriculum. An invalid file in `/srv/caddy/sites` stops it from restarting,
which takes every site on the server down. Networks, permissions and reload commands:
[server reference](https://github.com/clates/agentic-curriculum/blob/main/docs/reference/server.md) and
[Host another site](https://github.com/clates/agentic-curriculum/blob/main/docs/how-to/host-another-site.md).

## DNS

Managed in Squarespace Domains (ashleylates.com, then DNS). The nameservers are Google's
`ns-cloud-d*`, but Squarespace publishes to them.

| Name | Type | Value |
|---|---|---|
| `thecozycrumb` | A | the server's IPv4 address |

- Names are relative: `thecozycrumb`, not `thecozycrumb.ashleylates.com`.
- There is no AAAA record, because the server only accepts web traffic over IPv4.
- The zone also holds Proton Mail MX and TXT records. Changing them breaks email.

## GitHub Pages

The site moved from GitHub Pages on 2026-12-23. Pages is still turned on as a fallback, and `CNAME`
and `_config.yml` exist only for it. Replacing the A record with a CNAME to `clates.github.io` sends
visitors back to it.

## Checks

```sh
dig +short thecozycrumb.ashleylates.com                              # the server's address
curl -sI https://thecozycrumb.ashleylates.com | grep -i '^via'       # 1.1 Caddy
python3 deploy/check_site.py https://thecozycrumb.ashleylates.com    # 0 problems
gh run list --workflow site.yml --branch main --limit 3
```

## Git

Each person commits under their own git identity. Day-to-day editing guidance for Claude lives in
`/CLAUDE.md`.
