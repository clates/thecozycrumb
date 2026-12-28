# Add a backend and a database

This guide shows you how to add server-side code to the site, for things like saved orders, an admin
page, Stripe or automatic emails, and a Postgres database to go with it. It's for Chris, or for Claude
working with him.

The Cozy Crumb already has its backend and database: steps 1 to 6 are done. Step 7, the backups, isn't.

The website stays as it is. The backend runs next to it and answers everything under `/api/` and
`/admin/` on the same address, so there are no DNS, Caddy or deploy script changes.

If you only need a backend, leave out every part marked **database**.

Do steps 1 to 4 on a branch. Merging deploys, so finish step 5 first.

## 1. Create the backend

Put it in `app/`, in any language, with its own `app/Dockerfile`. It must:

- run as a non-root user and listen on port 8080
- expect full paths, such as `/api/orders` and `/admin/`
- have a `HEALTHCHECK` that requests `/api/healthz`. That address returns 200 only when the app works,
  including its database connection. Without a health check, a broken deploy counts as a success
- read all settings and secrets from environment variables
- **database**: connect using `DATABASE_URL`, and apply its migrations when it starts. A rollback
  doesn't undo migrations, so each one must also work with the previous version of the app

Start with only `/api/healthz`, get that live, and then build features.

## 2. Add it to the compose file

In `deploy/docker-compose.yml`, add these under `services:`, next to `web`:

```yaml
  backend:
    image: ${IMAGE:?IMAGE is set by deploy.sh}-app
    restart: unless-stopped
    mem_limit: 512m
    env_file: .env
    logging:
      driver: json-file
      options:
        max-size: "10m"
        max-file: "3"
    networks:
      default:
        aliases:
          - cozycrumb-backend
    depends_on: # database
      db:
        condition: service_healthy

  db: # database
    image: postgres:17
    restart: unless-stopped
    mem_limit: 256m
    env_file: .env
    logging:
      driver: json-file
      options:
        max-size: "10m"
        max-file: "3"
    volumes:
      - db_data:/var/lib/postgresql/data
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -h 127.0.0.1 -U cozycrumb -d cozycrumb"]
      interval: 5s
      timeout: 3s
      retries: 10
```

**Database**: add this at the end of the file:

```yaml
volumes:
  db_data:
```

Don't add `ports:` to either one. Docker's published ports bypass the server's own firewall rules.

## 3. Send `/api/` and `/admin/` to it

In `deploy/nginx.conf`, add this above `location / {`:

```nginx
  location ~ ^/(api|admin)/ {
    # Looked up per request, so the website still starts and works if the backend is down.
    resolver 127.0.0.11 valid=10s;
    set $backend http://cozycrumb-backend:8080;
    proxy_pass $backend;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-For $http_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto https;
  }
```

## 4. Build and check it in CI

In `.github/workflows/site.yml`:

1. In the `check` job, add this after the `Build` step:

   ```yaml
         - name: Build the backend
           run: docker build -t "$IMAGE-app" app
         - name: Write test settings
           working-directory: deploy
           run: |
             {
               echo POSTGRES_USER=cozycrumb
               echo POSTGRES_DB=cozycrumb
               echo POSTGRES_PASSWORD=ci-only
               echo DATABASE_URL=postgresql://cozycrumb:ci-only@db:5432/cozycrumb
             } > .env
   ```

2. At the end of the last step in `check`, after the `check_site.py` line, add:

   ```yaml
             curl -fsS "http://$ip:8080/api/healthz"
   ```

3. In the `release` job, add this before the `Deploy` step:

   ```yaml
         - uses: docker/build-push-action@v7
           with:
             context: app
             push: true
             tags: ${{ env.IMAGE }}-app
   ```

Run the backend's own tests in `check` too. Open a pull request and get it passing.

## 5. Create the settings on the server

Do this before merging, or the deploy fails and rolls back. As `deploy` on the server:

```bash
cd /srv/thecozycrumb
test -e .env && echo "STOP: .env already exists" || (
  umask 077
  PW="$(openssl rand -hex 24)"
  printf '%s\n' POSTGRES_USER=cozycrumb POSTGRES_DB=cozycrumb "POSTGRES_PASSWORD=$PW" \
    "DATABASE_URL=postgresql://cozycrumb:$PW@db:5432/cozycrumb" > .env
)
```

Without a database, create the file with your own settings instead. Add later secrets, such as Stripe
or email keys, to this file by hand, never to this repository. Leave the Postgres password alone: the
database keeps the one it was created with. To apply a change:

```bash
docker compose --env-file .deploy.env up -d --force-recreate backend
```

## 6. Merge and check

```bash
curl -fsS https://thecozycrumb.ashleylates.com/api/healthz
python3 deploy/check_site.py https://thecozycrumb.ashleylates.com
```

## 7. Back up the database

Do this before storing the first real order.

1. As `deploy` on the server, create `/srv/thecozycrumb/backup.sh` and make it executable with
   `chmod 700`:

   ```bash
   #!/usr/bin/env bash
   set -euo pipefail
   umask 077
   cd /srv/thecozycrumb
   mkdir -p backups
   out="backups/$(date +%F).dump"
   docker compose --env-file .deploy.env exec -T db pg_dump -U cozycrumb -Fc cozycrumb > "$out.tmp"
   mv "$out.tmp" "$out"
   find backups -name '*.dump' -mtime +14 -delete
   ```

2. Run it nightly by adding this line with `crontab -e`:

   ```
   15 7 * * * /srv/thecozycrumb/backup.sh
   ```

3. Copy `backups/` somewhere off this server every day, encrypted, because it holds customer details.
   A backup that's only on the same server is lost with it.

4. Test a restore into a scratch database, and look at the result:

   ```bash
   cd /srv/thecozycrumb
   C="docker compose --env-file .deploy.env exec -T db"
   $C createdb -U cozycrumb restore_test
   $C pg_restore -U cozycrumb -d restore_test < "$(ls -t backups/*.dump | head -1)"
   $C psql -U cozycrumb -d restore_test -c '\dt'
   $C dropdb -U cozycrumb restore_test
   ```

Never run `docker compose down -v` in `/srv/thecozycrumb`. It deletes the database.

## Before it handles real customers

- **Admin pages and their API need a login**, checked by the backend on every request. Everything under
  `/admin/` and `/api/` is on the public internet.
- **Work out prices and totals in the backend.** Anything sent by the browser can be changed.
- **For card payments, use Stripe Checkout**, so card details never reach this server. Mark an order paid
  only from a webhook whose signature you've verified, and expect the same webhook more than once.
- **Send email through a provider's API, or over SMTP on port 587.** Hetzner blocks outbound ports 25 and
  465 by default.

How the pieces fit together: [How the site is hosted](how-it-works.md).
