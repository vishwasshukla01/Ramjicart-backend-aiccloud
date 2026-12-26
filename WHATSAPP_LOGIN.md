# Customer WhatsApp login

1. Back up the database. Deploy both builds with WA_LOGIN=False and run python manage.py migrate (orders 0037). Keep Firebase Google sign-in enabled.
2. Confirm ramjicart_login_otp (Authentication, Copy code) is approved for the registered sender. Match WA_LANGUAGE (default en) and WA_VERSION (default v23.0) to the provider configuration.
3. In server secrets only set WA_NUMBER_ID (Phone Number ID, not the phone), WA_TOKEN (permanent messaging token), WA_LOGIN=True. Restart web workers. Never put tokens in frontend files or logs.
4. Enable WhatsAppPolicy in Django admin and set the daily per-number limit. Test on staging with a consenting number. Check both login paths, existing orders, 300-second resend delay and 600-second expiry.
5. To roll back disable the policy or set WA_LOGIN=False and restart. Keep verified links and migrations intact.
