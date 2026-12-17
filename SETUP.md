# Firebase web push setup

## What this implementation uses

Ramjicart's orders and restaurant ownership are stored in the Django database. The existing authenticated Django order APIs remain the source of truth; restaurant orders are refreshed every two seconds while the dashboard is open. FCM supplements that live path when a tab is in the background. Firestore stores only each Firebase user's FCM token documents.

The existing Firebase Auth initialization is reused. Firebase Messaging and Firestore browser SDKs are loaded only after an authenticated user enables notifications (or on a subsequent login when browser permission is already granted). The messaging worker is registered under `/push/` so it does not replace the site's existing offline `/sw.js`.

Restaurant actions intentionally follow the existing workflow: restaurant owners accept/reject, prepare, and mark orders ready; the assigned delivery-partner flow owns out-for-delivery and delivered transitions, including its pickup/completion checks. Push status messages cover those delivery-partner transitions as well.

## Manual setup

1. In Firebase Console, open **Project settings → Cloud Messaging → Web configuration** and generate/copy the Web Push certificate key pair (VAPID public key).
2. Set `FIREBASE_VAPID_KEY` to that public VAPID key in the Django API hosting environment. This is public configuration, not a private key. The frontend receives it from `/api/config/public`.
3. Ensure the Django API environment has the existing Firebase Auth variables configured: `FIREBASE_AUTH_ENABLED=True`, `FIREBASE_API_KEY` (keep the existing configured value), `FIREBASE_AUTH_DOMAIN`, `FIREBASE_PROJECT_ID`, and `FIREBASE_APP_ID`. `FIREBASE_STORAGE_BUCKET` and `FIREBASE_MESSAGING_SENDER_ID` default to this Firebase project's public values; override only if the project settings differ.
4. Configure the service account only on the Django API host, using either `FIREBASE_SERVICE_ACCOUNT_JSON` or `FIREBASE_SERVICE_ACCOUNT_FILE`. It must have Firebase Cloud Messaging send access and Firestore access. Never put this credential in the frontend repository or Cloudflare Pages variables. Service-account JSON files matching the ignored patterns in `.gitignore` must remain untracked.
5. In Firebase / Google Cloud, enable the **Firebase Cloud Messaging API (V1)** and create the Firestore database if it has not already been enabled.
6. Publish [firestore.rules](./firestore.rules) in Firebase Console → Firestore Database → Rules. These rules allow a signed-in user to manage only their own `users/{uid}/fcmTokens/{token}` documents. This repository had no prior rules file; if your deployed Firebase project has rules for other collections, merge this token match into those rules rather than removing them. Orders are not in Firestore, so customer and restaurant order access continues to be enforced by the existing Django API and its owner/customer checks.
7. Deploy the Django migration and code: run `python manage.py migrate`, then deploy/restart the API. Deploy the frontend directory to Cloudflare Pages with its root `_headers`, `_redirects`, and `firebase-messaging-sw.js` files included.

No Firebase Cloud Functions or Cloudflare Worker secret is required; the already-existing Django backend sends FCM messages using Firebase Admin and the backend-only service account.

## Firestore rules

```text
rules_version = '2';
service cloud.firestore {
  match /databases/{database}/documents {
    match /users/{uid}/fcmTokens/{token} {
      function isOwner() {
        return request.auth != null && request.auth.uid == uid;
      }

      function isValidToken() {
        return request.resource.data.keys().hasOnly([
            'token', 'role', 'createdAt', 'lastSeenAt', 'userAgent'
          ])
          && request.resource.data.token == token
          && request.resource.data.role in ['customer', 'restaurant']
          && request.resource.data.createdAt is timestamp
          && request.resource.data.lastSeenAt is timestamp
          && request.resource.data.userAgent is string;
      }

      allow read, delete: if isOwner();
      allow create, update: if isOwner() && isValidToken();
    }
  }
}
```

## Testing checklist

- [ ] After deploying the frontend, open `https://ramjicart.in/firebase-messaging-sw.js`. It must return JavaScript (not a 404 or HTML) with `Cache-Control: no-store, no-cache, must-revalidate`.
- [ ] Sign in as a customer and press **Notifications on karein**. Accept the browser prompt and confirm the token is saved once at `users/{uid}/fcmTokens/{token}` with the customer role.
- [ ] Sign in as an approved restaurant owner and enable notifications. Confirm that owner's token is saved with the restaurant role.
- [ ] On the restaurant dashboard press **Awaaz on karein** to unlock audio, then place a test order as the customer. Confirm the dashboard's visible alert and repeating sound appear within about two seconds; also verify the restaurant receives the background push when its tab is hidden.
- [ ] Accept the order, then move it through preparing, ready/delivery, and delivered using the existing order workflow. Confirm the customer receives the corresponding status push and can open `/orders/{orderId}` from the notification.
- [ ] Press **Test notification** on the restaurant dashboard and confirm the test push arrives.
- [ ] Enable notifications twice and confirm the same token document is updated rather than duplicated. Block notifications in browser site settings and confirm the Hinglish help message appears. To test stale-token cleanup, remove/revoke a test token and verify its Firestore token document is deleted after an FCM `UNREGISTERED`/invalid-argument response.
- [ ] Log out and confirm the current token document is removed.

On iPhone, web push is supported only after the site is added to the Home Screen (iOS/iPadOS 16.4 or later).
