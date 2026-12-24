# How the site is hosted (technical reference)

The Cozy Crumb runs as a container on the same server as agentic-curriculum. To add a backend or a
database, see [Add a backend and a database](add-a-backend.md).

```
push to main -> check (build, start, check_site.py) -> push image -> deploy.sh on the server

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
| `app/` | The order backend (FastAPI). `POST /api/orders` and `GET /api/healthz`. Settings are listed at the top of `app/cozy/main.py` |
| `deploy/check_orders.py` | Places test orders on a CI copy that has `EMAIL_DRY_RUN=1`. Never run it against the live site |

## Orders

- The order form posts JSON to `/api/orders`. The backend ignores prices from the browser: it reads
  `index.html` (each `article.item`'s `data-id`, `data-price` and `size-<id>` inputs) and
  `blocked-days.js` from the web container, cached for a minute, and applies the calendar's rules
  (2-day lead time, blocked days, 6 months ahead).
- Each order is saved to the `orders` table first, then emailed through Resend's API (ports 25 and
  465 are blocked) to `ORDER_EMAIL_TO`, with Reply-To set to the customer, and to the customer with
  Reply-To set to orders@. Failed emails are retried every minute (`email_attempts`, `last_email_error`).
- Order numbers are `CC-` plus 1000 + the row id.
- Look at orders: `docker compose --env-file .deploy.env exec db psql -U cozycrumb -c "select id, created_at, name, day, total_cents, owner_emailed_at from orders order by id desc limit 20"`.

## GitHub settings

| Name | Kind | Value |
|---|---|---|
| `DEPLOY_ENABLED` | variable | `true` turns deploys on |
| `DEPLOY_HOST` | secret | the server's address |
| `DEPLOY_SSH_KEY` | secret | private half of the deploy key, stored nowhere else |
| `DEPLOY_KNOWN_HOSTS` | secret | the server's SSH host key line |

`main` has no required reviews or checks, because Ashley publishes by pushing to it. Images are stored
at `ghcr.io/clates/thecozycrumb`, tagged with the commit SHA.

## Server

| Path | What |
|---|---|
| `/srv/thecozycrumb/` | `docker-compose.yml`, `.deploy.env` (current image), `current_sha`, `.env` (backend settings and secrets, mode 600) |
| `/srv/caddy/sites/thecozycrumb.caddy` | The site's address and where Caddy sends it |
| `/usr/local/sbin/thecozycrumb-deploy.sh` | Installed copy of `deploy/deploy.sh`, owned by root. CI can't update it |
| `/home/deploy/.ssh/authorized_keys` | Limits the deploy key to that script |

Caddy belongs to agentic-curriculum. An invalid file in `/srv/caddy/sites` stops it from restarting,
which takes both sites down. Networks, permissions and reload commands:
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
