# The website as-is: plain files served by nginx on port 8080, as a non-root user.
FROM nginxinc/nginx-unprivileged:stable-alpine

COPY deploy/nginx.conf /etc/nginx/conf.d/default.conf
# Only website file types are copied, so notes and settings in this folder never reach the web.
# New pages, photos and scripts are picked up without changing this file.
COPY *.html *.css *.js *.svg /usr/share/nginx/html/
COPY images/ /usr/share/nginx/html/images/

HEALTHCHECK --interval=5s --timeout=3s --retries=5 \
  CMD wget -q -O /dev/null http://127.0.0.1:8080/healthz || exit 1
