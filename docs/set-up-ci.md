# Set up CI and deploys for the ordering app

This guide shows you how to get from today's static site to a repository where every change to the
ordering app is tested, built and deployed to our server automatically. It's written for Chris, or
for a developer or agent working with him.

You need admin access to this repository, root SSH access to the server that runs
agentic-curriculum, and access to DNS in Squarespace.

Three rules apply throughout:

- **Ashley's publishing keeps working.** She pushes straight to `main`, and GitHub Pages publishes it.
  Don't require pull requests or status checks on `main`, and keep the workflow limited to `app/` and
  `deploy/`.
- **The live site stays on GitHub Pages.** The app gets a temporary address,
  `new.thecozycrumb.ashleylates.com`. Don't touch `CNAME` or the existing DNS record.
- **This repository is public.** Never commit passwords, customer details or order exports.

## 1. Keep the new folders off the public website

GitHub Pages publishes everything in this repository that isn't excluded. Before adding any app
code, add these lines under `exclude:` in `_config.yml`:

```yaml
  - app/
  - deploy/
```

In `CLAUDE.md`, add to the guardrails that `app/`, `deploy/` and `.github/` are Chris's area. The
"no build step" rule there still applies to the static site.

## 2. Create a minimal app

Put it in `app/`, in whatever language you choose. The rest of this guide relies on the following:

- `app/Dockerfile` has a stage named `test` that runs the linter and tests and fails if they fail.
- The Dockerfile's last stage is the production image. It runs as a non-root user and listens on
  port 8080.
- That last stage has a `HEALTHCHECK` that requests `/healthz`, which returns 200 only when the app can
  reach the database. Without it, a broken deploy counts as a success.
- The app reads its database address from `DATABASE_URL`.
- The app applies its database migrations when it starts. Each migration must also work with the
  previous version of the app, because a rollback doesn't undo migrations.

A page that says "hello" is enough for now. Get it deployed before building accounts and orders.

## 3. Add the compose file

Create `deploy/docker-compose.yml`:

```yaml
x-logging: &logging
  driver: json-file
  options:
    max-size: "10m"
    max-file: "3"

services:
  web:
    image: ${IMAGE:?IMAGE is set by deploy.sh}
    restart: unless-stopped
    logging: *logging
    env_file: .env
    mem_limit: 512m
    depends_on:
      db:
        condition: service_healthy
    networks:
      default:
      edge:
        aliases:
          - cozycrumb-web

  db:
    image: postgres:17
    restart: unless-stopped
    logging: *logging
    env_file: .env
    mem_limit: 256m
    volumes:
      - db_data:/var/lib/postgresql/data
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -h 127.0.0.1 -U cozycrumb -d cozycrumb"]
      interval: 5s
      timeout: 3s
      retries: 10

volumes:
  db_data:

networks:
  edge:
    external: true
```

Neither service publishes a port. Caddy reaches `web` over `edge`, and only `web` can reach `db`.

## 4. Add the deploy script

Create `deploy/deploy.sh`:

```bash
#!/usr/bin/env bash
# Installed root-owned at /usr/local/sbin/thecozycrumb-deploy.sh. It is the only command the CI key
# can run, so changes to it are installed by hand, not by CI.
set -euo pipefail

APP_DIR=/srv/thecozycrumb
IMAGE_REPO=ghcr.io/clates/thecozycrumb
RAW_BASE=https://raw.githubusercontent.com/clates/thecozycrumb

SHA="${SSH_ORIGINAL_COMMAND:-${1:-}}"
if [[ ! "$SHA" =~ ^[0-9a-f]{40}$ ]]; then
  echo "refusing: argument must be a 40-character commit SHA" >&2
  exit 2
fi

cd "$APP_DIR"
exec 9>.deploy.lock
flock -n 9 || { echo "another deploy is running" >&2; exit 3; }
PREV="$(cat current_sha 2>/dev/null || true)"

compose() { docker compose --env-file .deploy.env "$@"; }

# Steps are joined with && because `set -e` is ignored inside an `if`.
start() {
  curl -fsSL "$RAW_BASE/$1/deploy/docker-compose.yml" -o docker-compose.yml.new &&
    mv docker-compose.yml.new docker-compose.yml &&
    printf 'IMAGE=%s:%s\n' "$IMAGE_REPO" "$1" > .deploy.env &&
    compose pull --quiet &&
    compose up -d --remove-orphans --wait --wait-timeout 120
}

if start "$SHA"; then
  echo "$SHA" > current_sha
  # Keep this image and the previous one.
  docker images --format '{{.Repository}}:{{.Tag}}' \
    | grep -F "$IMAGE_REPO:" \
    | grep -v -F -e "$IMAGE_REPO:$SHA" ${PREV:+-e "$IMAGE_REPO:$PREV"} \
    | xargs -r docker rmi >/dev/null 2>&1 || true
  echo "deploy ok: $SHA"
  exit 0
fi

echo "deploy failed: $SHA" >&2
compose logs --tail 50 web >&2 || true
if [[ -n "$PREV" ]]; then
  echo "rolling back to $PREV" >&2
  start "$PREV" || echo "rollback failed too" >&2
fi
exit 1
```

## 5. Add the workflow

Create `.github/workflows/app.yml`. Pull requests run the `check` job only. Changes that reach
`main` are also built and deployed.

```yaml
name: App

on:
  pull_request:
    paths: ["app/**", "deploy/**", ".github/workflows/app.yml"]
  push:
    branches: [main]
    paths: ["app/**", "deploy/**", ".github/workflows/app.yml"]
  workflow_dispatch:

permissions:
  contents: read

env:
  IMAGE: ghcr.io/clates/thecozycrumb:${{ github.sha }}

jobs:
  check:
    runs-on: ubuntu-latest
    timeout-minutes: 15
    steps:
      - uses: actions/checkout@v7
      - name: Lint and test
        run: docker build --target test app
      - name: Build the production image
        run: docker build -t "$IMAGE" app
      - name: Start it with a real database
        working-directory: deploy
        run: |
          docker network create edge
          {
            echo POSTGRES_USER=cozycrumb
            echo POSTGRES_DB=cozycrumb
            echo POSTGRES_PASSWORD=ci-only
            echo DATABASE_URL=postgresql://cozycrumb:ci-only@db:5432/cozycrumb
          } > .env
          docker compose up -d --wait --wait-timeout 120 || { docker compose logs; exit 1; }

  release:
    if: github.ref == 'refs/heads/main' && github.event_name != 'pull_request'
    needs: check
    runs-on: ubuntu-latest
    timeout-minutes: 20
    # One release at a time.
    concurrency:
      group: production
      cancel-in-progress: false
    permissions:
      contents: read
      packages: write
    steps:
      - uses: actions/checkout@v7
      - uses: docker/login-action@v4
        with:
          registry: ghcr.io
          username: ${{ github.actor }}
          password: ${{ secrets.GITHUB_TOKEN }}
      - uses: docker/build-push-action@v7
        with:
          context: app
          push: true
          tags: ${{ env.IMAGE }}
      - name: Deploy
        env:
          DEPLOY_SSH_KEY: ${{ secrets.DEPLOY_SSH_KEY }}
          DEPLOY_HOST: ${{ secrets.DEPLOY_HOST }}
          DEPLOY_KNOWN_HOSTS: ${{ secrets.DEPLOY_KNOWN_HOSTS }}
        run: |
          install -m 700 -d ~/.ssh
          printf '%s\n' "$DEPLOY_SSH_KEY" > ~/.ssh/deploy_key
          chmod 600 ~/.ssh/deploy_key
          printf '%s\n' "$DEPLOY_KNOWN_HOSTS" > ~/.ssh/known_hosts
          ssh -i ~/.ssh/deploy_key -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes \
            "deploy@${DEPLOY_HOST}" "$GITHUB_SHA"
```

Open a pull request with everything so far and get `check` passing. **Don't merge it until steps 6 to 8
are done**, because merging deploys.

## 6. Prepare the server

1. On your computer, create a key used only for this repository's deploys:

   ```bash
   ssh-keygen -t ed25519 -N '' -C thecozycrumb-ci -f ~/.ssh/thecozycrumb_ci
   ```

2. Copy `deploy/deploy.sh` and `~/.ssh/thecozycrumb_ci.pub` to `/root/` on the server with `scp`.

3. On the server, as root, create the directories and install the script:

   ```bash
   install -d -o deploy -g deploy -m 755 /srv/thecozycrumb /srv/caddy/sites
   install -o root -g root -m 755 /root/deploy.sh /usr/local/sbin/thecozycrumb-deploy.sh
   ```

4. Allow the key to run that script and nothing else. This adds a line and leaves the
   agentic-curriculum key alone:

   ```bash
   echo "command=\"/usr/local/sbin/thecozycrumb-deploy.sh\",restrict $(cat /root/thecozycrumb_ci.pub)" \
     >> /home/deploy/.ssh/authorized_keys
   ```

5. Write the app's settings with a random database password. Run this once only: Postgres keeps the
   first password it sees.

   ```bash
   PW="$(openssl rand -hex 24)"
   install -o deploy -g deploy -m 600 /dev/null /srv/thecozycrumb/.env
   cat > /srv/thecozycrumb/.env <<ENV
   POSTGRES_USER=cozycrumb
   POSTGRES_DB=cozycrumb
   POSTGRES_PASSWORD=$PW
   DATABASE_URL=postgresql://cozycrumb:$PW@db:5432/cozycrumb
   ENV
   ```

6. If `swapon --show` prints nothing, add 2 GB of swap:

   ```bash
   fallocate -l 2G /swapfile && chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile
   echo '/swapfile none swap sw 0 0' >> /etc/fstab
   ```

## 7. Add the GitHub secrets

`DEPLOY_HOST` is the server's address. The `ssh-keyscan` output must match the server line you
already trust in your own `~/.ssh/known_hosts`.

```bash
gh secret set DEPLOY_SSH_KEY -R clates/thecozycrumb < ~/.ssh/thecozycrumb_ci
gh secret set DEPLOY_HOST -R clates/thecozycrumb
ssh-keyscan -t ed25519 <server address> | gh secret set DEPLOY_KNOWN_HOSTS -R clates/thecozycrumb
```

## 8. Give the app a temporary address

1. In Squarespace, add an **A** record named `new.thecozycrumb` that points at the server. Don't add
   an AAAA record.

2. On the server, create `/srv/caddy/sites/thecozycrumb.caddy`:

   ```
   new.thecozycrumb.ashleylates.com {
     encode zstd gzip
     header X-Robots-Tag noindex
     reverse_proxy cozycrumb-web:8080
   }
   ```

3. Make it readable, then validate and reload Caddy:

   ```bash
   chmod 644 /srv/caddy/sites/thecozycrumb.caddy
   cd /srv/curriculum
   C="docker compose --env-file .deploy.env exec -T caddy"
   $C caddy validate --config /etc/caddy/Caddyfile && $C caddy reload --config /etc/caddy/Caddyfile
   ```

   If validation fails, fix or remove the file straight away. An invalid file stops Caddy from
   restarting, which takes agentic-curriculum down too.

## 9. Deploy and check

1. Merge the pull request and watch the run with `gh run watch`.

2. If the deploy step can't pull the image, open the `thecozycrumb` package on GitHub, set its
   visibility to public under **Package settings**, then re-run the failed job.

3. Check the app, the current bakery site and agentic-curriculum:

   ```bash
   curl -sI https://new.thecozycrumb.ashleylates.com/healthz | head -1   # HTTP/2 200
   curl -sI https://thecozycrumb.ashleylates.com | grep -iE '^HTTP|^server'   # 200, GitHub.com
   curl -sI https://homeschool.chrislates.com | head -1
   curl -s -o /dev/null -w '%{http_code}\n' https://thecozycrumb.ashleylates.com/deploy/deploy.sh   # 404
   ```

4. Test the rollback. Add `FAIL_HEALTH=1` to `/srv/thecozycrumb/.env`, then merge a change that makes
   `/healthz` return 500 when `FAIL_HEALTH` is set. The run should go red while the temporary address
   keeps working on the previous version. Then revert the change and remove the setting.

## Before the first real order

CI doesn't cover these, and the app shouldn't take real orders without them:

- A nightly `pg_dump` copied off the server, with a restore you have tested.
- Order emails sent through an email provider's API, because Hetzner blocks outbound ports 25 and
  465 by default.
- If customers pay by card on the site, a hosted checkout such as Stripe or Square.

Moving `thecozycrumb.ashleylates.com` itself from GitHub Pages to the app is a separate job.

Related: [How the site is hosted](how-it-works.md) and
[Host another site on the same server](https://github.com/clates/agentic-curriculum/blob/main/docs/how-to/host-another-site.md).
