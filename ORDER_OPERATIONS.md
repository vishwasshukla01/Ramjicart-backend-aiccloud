# Running order maintenance

Install requirements and run python manage.py migrate before serving the new backend. Deploy checkout.html with this release. Use PostgreSQL for row locking in production.

Run one supervised process alongside the web service with the same database and Cashfree settings.

    python manage.py process_restaurant_orders --loop --interval 60

Alternatively schedule the command without --loop once a minute, without overlapping runs. Monitor its output and restart on failure. Each pass handles up to 500 restaurant timeouts, 100 payment checks and 100 refund checks. Monitor oldest pending orders and gateway errors. The worker retries unsettled gateway refunds after two minutes. Check manual reviews individually.

PAYMENT_HOLD_MINUTES defaults to 15. A still-active unpaid checkout can expire locally after that interval. Gateway outages postpone release. Keep Cashfree webhooks enabled for late payments and reconcile against gateway reports. A late successful payment on a closed order enters the refund flow. Restaurants have 15 minutes to accept even scheduled orders.

Set CATALOG_REDIS_URL to a private Redis endpoint shared by the web and admin services. Use a dedicated database for this environment. Only the public category list is cached for 60 seconds. Leave blank to bypass Redis.

In Django Admin set Free Slot price and a local same-day cutoff. At or after cutoff the scheduled date advances to tomorrow. With an empty cutoff, only the configured time text is shown. Choose neutral time text such as 5-7 pm. Review no-shows and cash discrepancies manually. Record receipt references only after verifying settlement. Team review flags do not automatically cancel or refund an order.

## Website availability and checkout

The owner opens Website control from the admin dashboard at `/admin/orders/websitecontrol/1/change/`. Migration 0042 creates row 1 in Normal mode. The checkboxes apply in every mode. Only a superuser can edit these controls. Review changes in Website control history and the Django admin log.

| Mode | Effect on new activity |
| --- | --- |
| Normal | Existing feature settings and manual pauses apply. |
| Lite | Simplified storefront with promotions, rewards and redemptions paused. Checkout retains its configured payment method. |
| Emergency | Lite plus cash at handover for new orders and a pause on new Daily subscriptions and advances. Existing plans can still be managed. |
| Automatic | Three qualifying server failures within two minutes pause that feature for two minutes. Three simultaneous automatic pauses trigger Emergency. High five-minute load on Linux triggers Lite at 1.5 times the available CPU count. |

Automatic recovery uses real traffic. After the cooldown, requests are allowed again. Three successful requests clear the incident. A failed retry starts another cooldown. There are no scheduled test charges or OTPs. The load check is a heuristic. It cannot detect every outage, a browser-only bug, low memory or a dead database. Automatic pauses cover ad delivery, rewards, new Daily subscription and payment requests, WhatsApp code requests and gateway creation errors on customer checkout. A manual pause stays in effect until the owner clears it. Changing modes resets automatic incident counters. Review the event history for failed referral credits before issuing any manual adjustment.

The public configuration returns `siteMode`, `pausedFeatures`, `cashfreeEnabled` and `whatsappLogin`. Customers should refresh an old checkout if the payment mode changes. New checkout requests send `expectOnline` and a stable `checkoutKey`. The server checks for a previous order first. Retry the same key after a timeout. Confirm the earlier order and gateway status before attempting a different payment. A new offline order collects the full customer total at handover. After a successful online charge the remaining amount excludes the gateway payment. Restaurant payout is a separate accounting value. Reconcile COD collections, commission and driver handover before enabling this mode in production. Existing payment verification, refunds and signed webhooks remain available.

### Maintenance map

| Area | Start here |
| --- | --- |
| Customer order and quote | checkout.html, orderpage.html, orders/views.py |
| Permissions and feature pauses | orders/api.py, orders/views.py, orders/admin.py, orders/models.py |
| Restaurant dashboard and driver | resturenthomepage.html, resturentorderpage.html, resturentdeliverypage.html |
| Browser API and events | js/api.js, orders/streaming.py, orders/order_events.py, SSE_DEPLOYMENT.md |
| Login, rewards, ads and subscriptions | orders/whatsapp.py, orders/rewards.py, orders/ads.py, orders/daily.py |
| Background jobs | NOTIFICATIONS.md and the maintenance command above |

### Release and recovery

1. Use a separate database and non-production credentials for development and staging. Keep .env and database dumps outside Git. Use a new branch per change. Record both release commit IDs before switching traffic.
2. Run `python manage.py check`, `python manage.py makemigrations --check --dry-run` and `python manage.py test orders notifications --noinput` with a test environment. Run `python build_headers.py --check` in the frontend directory. GitHub checks run on push and pull requests once the workflows are pushed and Actions is enabled. They do not deploy.
3. Verify a recent backup and test a restore into a separate empty PostgreSQL database. A dump read check alone does not exercise a restore. The companion ramjicart-backup.sh is outside the repositories. Install it separately as a root-only script on the VPS after checking its project path. For a daily 03:10 server-time run, an example root crontab entry is `10 3 * * * /bin/sh /root/ramjicart-backup.sh >> /root/ramjicart-backup.log 2>&1`. Monitor free space and backup age. The script retains every dump locally and stops below 1 GiB free. Set retention and encrypted off-host copies separately. Back up media and configuration separately.
4. Review `python manage.py migrate --plan`. Apply migrations through orders 0042 before restarting the new backend, then publish the matching frontend. Leave controls in Normal while validating both builds. Test all modes on staging including a pending payment, duplicate retry, a driver OTP and a cancelled order. Check `/ready/` for a 200 response and `{"ready":true}`. This checks the database and control row. Check notification and payment delivery separately.
5. If a release fails, restore the matched previous application builds and service configuration. Keep additive tables and payment records. An older build may ignore emergency controls. Reconcile open orders before reopening checkout. Never restore an old dump over new paid orders without reconciliation.
