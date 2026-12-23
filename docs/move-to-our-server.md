# Move the website to our server

This guide shows you how to move the current site, unchanged, from GitHub Pages to the server that
runs agentic-curriculum. It's written for Chris. You need admin access to this repository, root SSH
access to the server, and access to DNS in Squarespace.

GitHub Pages keeps serving the real address until step 5, and Ashley can keep publishing throughout.
Don't require pull requests on `main`: she publishes by pushing to it.

## 1. Prepare the server

1. On your computer, create a key used only for this repository's deploys, and copy it over with the
   deploy script:

   ```bash
   ssh-keygen -t ed25519 -N '' -C thecozycrumb-ci -f ~/.ssh/thecozycrumb_ci
   scp deploy/deploy.sh ~/.ssh/thecozycrumb_ci.pub root@<server>:/root/
   ```

2. On the server, as root, check that the shared network exists. If this fails, deploy
   agentic-curriculum first:

   ```bash
   docker network inspect edge --format '{{.Name}}'
   ```

3. Create the directories, install the script, and allow the key to run only that script:

   ```bash
   install -d -o deploy -g deploy -m 755 /srv/thecozycrumb /srv/caddy/sites
   install -o root -g root -m 755 /root/deploy.sh /usr/local/sbin/thecozycrumb-deploy.sh
   echo "command=\"/usr/local/sbin/thecozycrumb-deploy.sh\",restrict $(cat /root/thecozycrumb_ci.pub)" \
     >> /home/deploy/.ssh/authorized_keys
   ```

## 2. Turn on deploys

1. Add the secrets. `DEPLOY_HOST` is the server's address. The `ssh-keyscan` line must match the one
   already in your own `~/.ssh/known_hosts`.

   ```bash
   gh secret set DEPLOY_SSH_KEY -R clates/thecozycrumb < ~/.ssh/thecozycrumb_ci
   gh secret set DEPLOY_HOST -R clates/thecozycrumb
   ssh-keyscan -t ed25519 <server> | gh secret set DEPLOY_KNOWN_HOSTS -R clates/thecozycrumb
   ```

2. Switch deploys on and run the first one:

   ```bash
   gh variable set DEPLOY_ENABLED --body true -R clates/thecozycrumb
   gh workflow run site.yml -R clates/thecozycrumb
   ```

3. If the deploy step can't pull the image, open the `thecozycrumb` package on GitHub, set it to
   public under **Package settings**, and re-run the failed job.

## 3. Put it on a temporary address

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

3. Validate and reload Caddy:

   ```bash
   chmod 644 /srv/caddy/sites/thecozycrumb.caddy
   cd /srv/curriculum
   C="docker compose --env-file .deploy.env exec -T caddy"
   $C caddy validate --config /etc/caddy/Caddyfile && $C caddy reload --config /etc/caddy/Caddyfile
   ```

   If validation fails, fix or remove the file straight away. An invalid file stops Caddy from
   restarting, which takes agentic-curriculum down too.

## 4. Check the copy

```bash
git pull --ff-only
python3 deploy/check_site.py https://new.thecozycrumb.ashleylates.com
```

It should report 0 problems. Then open the address on a phone, add something to the cart, and go
through the order form to the point where the email opens.

## 5. Switch the real address

Pick a quiet time. Visitors may see a certificate warning for a minute or so.

1. In Squarespace, lower the TTL on the `thecozycrumb` CNAME record to the minimum, then wait out the
   old TTL (4 hours).

2. Replace that CNAME record with an **A** record, also named `thecozycrumb`, that points at the
   server. Leave the mail records alone.

3. When `dig +short thecozycrumb.ashleylates.com @1.1.1.1` prints only the server's address, replace
   the site file with this, then validate and reload as in step 3:

   ```
   thecozycrumb.ashleylates.com {
     encode zstd gzip
     header X-Content-Type-Options nosniff
     reverse_proxy cozycrumb-web:8080
   }

   new.thecozycrumb.ashleylates.com {
     redir https://thecozycrumb.ashleylates.com{uri}
   }
   ```

4. Check it:

   ```bash
   python3 deploy/check_site.py https://thecozycrumb.ashleylates.com
   curl -sI https://thecozycrumb.ashleylates.com | grep -i '^server'   # must not say GitHub.com
   ```

**To go back**, restore the CNAME record to `clates.github.io`. GitHub Pages is still running.

## 6. Finish up

Do this a few days later, once you're happy with it:

1. Turn off GitHub Pages in the repository settings, then delete `CNAME` and `_config.yml`.
2. In `CLAUDE.md`, replace the "Confirm it's live" command with
   `gh run list --workflow site.yml --branch main --limit 1` (wait for `success`), and remove the mentions
   of GitHub Pages, `CNAME` and `_config.yml`. Allow that command in `.claude/settings.json`.
3. In `CLAUDE.md`, add `Dockerfile`, `deploy/` and `.github/` to the list of things that are Chris's
   area.
4. Update `docs/how-it-works.md` to describe the new hosting.
