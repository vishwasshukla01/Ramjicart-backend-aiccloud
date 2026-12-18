# Ramjicart security rollout

Local development uses the ignored .env and SQLite. In PowerShell set $env:DEBUG='true' only in the local shell and run python manage.py runserver 127.0.0.1:8000. Serve the frontend over HTTP on localhost or 127.0.0.1 on port 5500 or 8080, using the same hostname as the backend. The checked-in frontend config.js still points at the public API. For isolated testing override API_URL locally to the local Django origin. Never put a secret in the frontend.

## Before any release

1. Back up the database and verify restoration. Keep separate production secrets in the hosting secret manager. Use DEBUG=False, PUBLIC_API_DOCS=False, ALLOWED_HOSTS=api.ramjicart.in and exact CORS_ALLOWED_ORIGINS for the approved HTTPS frontend origins only. Confirm the domain names first. Do not copy the local .env. Keep admin CSRF origins restricted to the actual admin origin.
2. Configure HTTPS on the frontend and API under the same site. The browser uses host-only Strict HttpOnly cookies. A separate hosting provider domain will not work with these cookies. Have the trusted reverse proxy replace client-supplied forwarding headers and restrict direct origin access. Check the actual client IP in rate-limit logs. Set SECURITY_REDIS_URL to a protected shared Redis service for consistent throttling across workers.
3. Install requirements.txt, run python manage.py migrate and python manage.py collectstatic --noinput, then python manage.py check --deploy. Enable HSTS preload only after reviewing all subdomains and the long-term implications. Do not submit the domain automatically.
4. Restrict /admin/ to trusted staff during enrollment. With ADMIN_REQUIRE_OTP=false register a confirmed TOTP device for each staff account in Django admin. Scan the device QR in an authenticator privately. Keep a separately enrolled recovery administrator and a secure recovery process. Set ADMIN_REQUIRE_OTP=true and restart all backend workers. Verify password-only access is denied, authenticator sign-in works and staff have only required permissions. Secure hosting, email, Firebase and payment provider accounts with MFA too.
5. Release the backend before the matching frontend. Existing browser sessions may require a fresh login. Run python build_headers.py in the frontend after inline script changes, then python build_headers.py --check. Preserve _headers and avoid HTML/script rewriting. Verify CSP, frame blocking and nosniff on real responses. Clear stale JS and page caches together.
6. Test staging login, logout, token refresh, notifications, restaurant event streaming, location, Firebase redirects, Cashfree sandbox checkout, signed webhooks and refunds. Confirm CORS preflights, cookies, CSP and error logs in a real browser. Check native bearer clients separately if used.
7. Configure edge rate limiting and bot filtering, preserving signed payment callbacks. Forward ramjicart.security warnings to monitoring and alert on repeated denials, payment errors and unusual admin activity. Keep credentials, OTPs, cookies and personal details out of logs. Schedule encrypted backups, restoration drills and python manage.py flushexpiredtokens daily. Review dependencies periodically.

References

- https://docs.djangoproject.com/en/5.2/howto/deployment/checklist/
- https://django-otp-official.readthedocs.io/en/stable/auth.html
- https://developers.cloudflare.com/pages/configuration/headers/
- https://hstspreload.org/
