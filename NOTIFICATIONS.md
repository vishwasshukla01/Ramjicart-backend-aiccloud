# Ramjicart notifications

## Deployment

Apply migrations before serving the updated application with python manage.py migrate. Serve the updated frontend including sw.js. The inbox is part of Django. Run one supervised python manage.py process_notifications --loop worker for nearby offers, reminders, city campaigns and push. The command without --loop runs one pass. The existing process_restaurant_orders worker still manages payment timeouts and refunds.

Push defaults to off. Enable only with HTTPS, Firebase Cloud Messaging, the project's public web configuration, FIREBASE_MESSAGING_SENDER_ID, FIREBASE_VAPID_PUBLIC_KEY and server-side FIREBASE_SERVICE_ACCOUNT_FILE or FIREBASE_SERVICE_ACCOUNT_JSON configured. Set NOTIFICATIONS_PUSH_ENABLED=True on both web and worker. Never include Admin credentials in frontend files. Test on a staging device with consent before enabling in production. Device alerts use generic text. No customer address, OTP or order details are sent to the lock screen.

## Changes and tests

* orders/dispatch.py owns distance and GPS freshness. orders/inventory.py owns deductions and stock restoration.
* notifications/events.py owns order and refund messages and recipients. Event keys prevent repeats for the same order status. If introducing a repeatable transition, include its unique occurrence in the key.
* notifications/api.py handles authenticated inbox pagination, read cursors, opt-in city and devices. The visible tab polls only the unread count every 90 seconds. The bell fetches history.
* notifications/jobs.py checks nearby offers, scheduled dates and 30-minute preparation reminders. Admin campaigns require an enabled flag, a due time and a matching voluntary city subscription. Test on an isolated database before running on live data.
* notifications/push.py handles device retries. In-app notices remain available if push fails. Re-enable device alerts after clearing browser data.
* Run python manage.py test notifications orders on an isolated database. Push transport is mocked in tests. Confirm order sound with the existing restaurant sound control and streaming connection.

## Immediate order pushes

On PostgreSQL the existing --loop process also listens on ramjicart_push_ready using a dedicated session. Use a direct or session-pooled connection that supports LISTEN. Restart both Gunicorn and the notification worker after updating. No migration is needed for this change. Allow two additional database sessions for the listener and its order queries. Keep the 30-second sweep for missed events, scheduled promotions and retries. SQLite and one-shot runs use only the sweep. The wake signal contains no customer data. Firebase and device delivery times may vary.
