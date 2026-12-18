# Running order maintenance

Install requirements and run python manage.py migrate before serving the new backend. Deploy checkout.html with this release. Use PostgreSQL for row locking in production.

Run one supervised process alongside the web service with the same database and Cashfree settings.

    python manage.py process_restaurant_orders --loop --interval 60

Alternatively schedule the command without --loop once a minute, without overlapping runs. Monitor its output and restart on failure. Each pass handles up to 500 restaurant timeouts, 100 payment checks and 100 refund checks. Monitor oldest pending orders and gateway errors. The worker retries unsettled gateway refunds after two minutes. Check manual reviews individually.

PAYMENT_HOLD_MINUTES defaults to 15. A still-active unpaid checkout can expire locally after that interval. Gateway outages postpone release. Keep Cashfree webhooks enabled for late payments and reconcile against gateway reports. A late successful payment on a closed order enters the refund flow. Restaurants have 15 minutes to accept even scheduled orders.

Set CATALOG_REDIS_URL to a private Redis endpoint shared by the web and admin services. Use a dedicated database for this environment. Only the public category list is cached for 60 seconds. Leave blank to bypass Redis.

In Django Admin set Free Slot price and a local same-day cutoff. At or after cutoff the scheduled date advances to tomorrow. With an empty cutoff, only the configured time text is shown. Choose neutral time text such as 5-7 pm. Review no-shows and cash discrepancies manually. Record receipt references only after verifying settlement. Team review flags do not automatically cancel or refund an order.
