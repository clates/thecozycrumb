# How the site is hosted (technical reference)

The Cozy Crumb runs in its own Docker Compose project. For backend setup and backups, see
[Add a backend and a database](add-a-backend.md).

```
merge to main -> check (build, test, start, check_site.py, check_orders.py) -> browser -> push image -> deploy.sh on the server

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
| `deploy/check_orders.py` | Places test orders on a CI copy that has `EMAIL_DRY_RUN=1`. Never run it against the live site |
| `app/tests/` | The backend's tests. `test_mail_postgres.py` is skipped unless `TEST_DATABASE_URL` is set, as it is in CI. Never set it to the live database |
| `tests/checkout.test.js` | Tests the cart and checkout in a real browser, with mock replies instead of the backend |
| `deploy/backup.sh` | Nightly database backup. Installed by hand on the server, see [step 7](add-a-backend.md#7-back-up-the-database) |

## Orders

Customers tap **Place my order** on the website. The backend checks the order, saves it, answers the
customer straight away, and then emails it in the background through Proton's SMTP service
(`smtp.protonmail.ch:587`, STARTTLS) as orders@ashleylates.com:
- **to Ashley** (orders@), with everything the customer entered and Reply-To set to the customer
- **to the customer**, as a copy with only the items, day, pickup or delivery and payment choice.
  Nothing the customer typed goes in it, so the form can't be used to send strangers a message from
  orders@. At most `CUSTOMER_EMAILS_PER_DAY` copies go out in 24 hours (default 40), and
  `CUSTOMER_EMAILS_PER_RECIPIENT_PER_DAY` to one address (default 2). Past a limit, the order is still
  saved and emailed to Ashley, and the skipped copy is logged and noted in `customer_skipped`.
  A copy counts from just before it's sent (`customer_reserved_at`), so copies sent at the same moment
  can't pass a limit together. If the mail server refuses it, it stops counting. If the outcome is
  unknown, such as a dropped connection, it counts for 24 hours, and a retry doesn't count twice.

If sending fails, it's retried after 1, 2, 4, 8 ... minutes (at most 6 hours apart) for
`EMAIL_RETRY_DAYS` (default 7), with the same `Message-ID`. Then it logs `GAVE UP` and sets
`email_gave_up_at`. Logs and `last_email_error` hold only the error's type and code. Payment is still
Venmo or cash, arranged by Ashley when she confirms.

The backend logs in to the mail server when it starts and every 15 minutes, without sending anything.
After a rejected login it tries again in 5 minutes, and after any other failure in about 30 seconds.
`GET /api/healthz` reports the last result and never logs in itself. It's public, so it leaves out
addresses, counts, and the text of mail server and database errors:

| Field | Value | Meaning |
|---|---|---|
| `ok` | `true` or `false` | Whether the health check passes: 200 if it does, 503 if not |
| `error` | text | The kind of problem. Only there when `ok` is `false` |
| `orders_enabled` | `true` or `false` | The `ORDERS_ENABLED` setting |
| `email` | `ok` | The last login or send worked |
| | `checking` | No login has finished since the backend started |
| | `rejected` | The mail server refused the token, for example because it was revoked |
| | `unreachable` | The last login failed for another reason |
| | `not set up` | `SMTP_TOKEN` is missing or still the placeholder `replace-with-proton-smtp-token` |
| | `dry run` | `EMAIL_DRY_RUN=1` |
| `owner_emails_overdue` | `true` | An order's email to Ashley is still unsent after 30 minutes, or was given up on. The number of orders is in the log |

While ordering is on (`ORDERS_ENABLED`, default `1`), the health check fails and new orders get a 503
unless `email` is `ok` or `dry run`, so a deploy without working email rolls back. `unreachable` is
allowed for 30 minutes after the last login that worked. Overdue emails don't fail the health check or
stop orders. An order stops counting as overdue when its email is sent or its `email_wanted` is set to
`false`.

To pause ordering, set `ORDERS_ENABLED=0`: orders get a 503 and nothing is saved. Never set
`EMAIL_DRY_RUN=1` on the server: orders would be saved but no one would be emailed. A dry run doesn't
retry emails that failed earlier, so they stay unsent.

Server settings in `/srv/thecozycrumb/.env` (never in this repository):

```
SMTP_USERNAME=orders@ashleylates.com
SMTP_TOKEN=replace-with-proton-smtp-token
```

The token comes from Proton (Settings, then All settings, then IMAP/SMTP, then SMTP tokens) and needs a
paid plan. After changing `.env`: `docker compose --env-file .deploy.env up -d --force-recreate backend`.

How an order is checked:
- The backend ignores prices from the browser. It reads, from the web container and cached for a
  minute: `index.html` (each `article.item`'s `data-id`, `data-price` and `size-<id>` radios, prices in
  dollars or dollars and cents), `blocked-days.js`, and `LEAD_DAYS` and `MONTHS_AHEAD` from `script.js`.
  So prices, closed days and the lead time are only ever changed on the website.
- The pickup and payment choices must match the form's radio values. `app/tests/test_rules.py` fails if
  they don't.
- Each order carries an `order_key` made by the browser and unique in the database. The browser stores it
  with the cart's items, but no customer details, so a retry reuses it, even after a refresh. Changing the
  cart or finishing the order clears it.
- A retry with the same details gets the saved order's number and total. Nothing is saved or emailed
  again. Extra spaces, capitals in the email address and an address sent with a pickup order don't count
  as differences.
- A retry with different details is refused (409) and the saved order stays as it was. The customer is
  asked to email orders@ashleylates.com to change it.
- Retries are answered before the email, menu, calendar and price checks, so they still work while email
  is down. `ORDERS_ENABLED=0` refuses them too.
- The browser refreshes saved cart prices from the page when it loads, and sends the total the customer
  saw. If the menu gives a different total, the order is refused (409) and the customer is asked to
  refresh and check the new total.
- A hidden field (`cc_hp_extra` on the form, `trap` in the request) catches bots. If it's filled in, the order is refused with an error.
- Order numbers are `CC-` plus 1000 + the row id. Amounts are stored in cents.
- Look at orders: `docker compose --env-file .deploy.env exec db psql -U cozycrumb -c "select id, created_at, name, day, total_cents, owner_emailed_at, customer_emailed_at, customer_skipped, last_email_error from orders order by id desc limit 20"`.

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
| `/usr/local/sbin/thecozycrumb-deploy.sh` | Installed copy of `deploy/deploy.sh`, owned by root. CI can't update it |
| `/home/deploy/.ssh/authorized_keys` | Limits the deploy key to that script |

## Shared HTTPS

The private infrastructure repository owns Caddy, the site route, certificates and the external
`edge` network. Only the web container joins that network, under the alias `cozycrumb-web` on
port 8080. The backend and database use the project's default network. Deploying or rolling
back the application leaves the proxy configuration unchanged.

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
