# Live order updates

The restaurant order stream uses Django ASGI and PostgreSQL `LISTEN/NOTIFY`.
Run the application migrations through 0042 first. The current browser pages use
one shared LISTEN session per active ASGI event loop for customer, restaurant
and delivery refresh hints. The older restaurant /events endpoint retains a
dedicated session per legacy client. Use a direct PostgreSQL connection or a
session-pooled connection. Transaction-pooling PgBouncer endpoints cannot
support `LISTEN`.

The repository currently has no Gunicorn/Uvicorn, Nginx, or Caddy deployment
configuration. The following are the required server-side changes; none have
been applied to a server.

## Application server

Install the requirements after deploying the code:

```sh
python -m pip install -r requirements.txt
```

Replace the WSGI Gunicorn target with the ASGI target and Uvicorn worker:

```sh
gunicorn ramjicart.asgi:application \
  --bind 127.0.0.1:8000 \
  --worker-class uvicorn_worker.UvicornWorker \
  --workers 2 \
  --timeout 120 \
  --graceful-timeout 30
```

For a systemd unit, the corresponding `ExecStart` is:

```ini
ExecStart=/path/to/venv/bin/gunicorn ramjicart.asgi:application --bind 127.0.0.1:8000 --worker-class uvicorn_worker.UvicornWorker --workers 2 --timeout 120 --graceful-timeout 30
```

Alternatively, run Uvicorn directly instead of Gunicorn (do not run both on the
same bind address):

```sh
uvicorn ramjicart.asgi:application \
  --host 127.0.0.1 \
  --port 8000 \
  --workers 2 \
  --proxy-headers \
  --forwarded-allow-ips=127.0.0.1
```

Keep the production `DATABASE`/`DATABASE_URL` pointed at PostgreSQL. The
database role needs its existing database connection permission. Ensure
PostgreSQL and any session pooler have capacity for listeners, normal ORM work
and any legacy dashboard sessions. Retain the working WSGI service for rollback.
If the existing site uses a Unix socket, align the proxy target and application
bind. A separate ASGI process can handle just the stream paths below.
Measure memory and connection use on staging before deciding worker counts.

## Nginx

Add this stream location inside the existing HTTPS `server` block, before
any broader `/api/` location:

```nginx
location ~ ^/api/(restaurant/orders/(events|updates)|delivery/orders/events|customer/orders/[0-9a-fA-F-]+/events)$ {
    proxy_pass http://127.0.0.1:8000;
    proxy_http_version 1.1;
    proxy_set_header Host $host;
    proxy_set_header Authorization $http_authorization;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_set_header Connection "";
    proxy_buffering off;
    proxy_cache off;
    gzip off;
    proxy_read_timeout 75s;
    proxy_send_timeout 75s;
}
```

The 15-second SSE heartbeat must remain shorter than `proxy_read_timeout`.
Keep the existing `/api/` proxy and static frontend routes unchanged.

## Caddy

Use the SSE-specific handler before the existing catch-all reverse proxy:

```caddyfile
example.com {
    @events path /api/restaurant/orders/events /api/restaurant/orders/updates /api/customer/orders/*/events /api/delivery/orders/events
    handle @events {
        reverse_proxy 127.0.0.1:8000 {
            flush_interval -1
        }
    }

    handle {
        reverse_proxy 127.0.0.1:8000
    }
}
```

Caddy forwards the incoming `Authorization` header by default. Keep the
existing static-frontend handling if the frontend is served separately.

## Verification after deployment

Run `python manage.py check`, confirm the stream response has
`Content-Type: text/event-stream`, and verify that proxy buffering is disabled.
Open two restaurant accounts and confirm an order event appears only in the
owning restaurant panel. An order using Cashfree must not appear until Cashfree
confirms payment. No live verification or deployment was performed locally.

A WSGI request returns pollOnly and keeps timed updates active. Check that the
browser receives a heartbeat within 15 seconds on ASGI. Preserve cookies, Origin
and X-Requested-With at the proxy. Never put access tokens in stream URLs.
Break the stream on staging and confirm that customer tracking and partner lists
resume polling. Reconnect and compare a customer order status, an incoming offer
and the restaurant alert against the database. Keep the initial payment check
and webhook path on the regular API. The stream carries refresh hints only.
