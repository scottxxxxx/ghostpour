# Adding an app or a store to GhostPour

This is the checklist for two jobs: registering a new app, and turning on Google Play or Amazon purchases. Everything here is config and secrets. No code change is needed for either.

It assumes these PRs have landed: #1291 (store layer), #1292 (Google Play), #1293 (Amazon), #1294 (app registry), #1301 (log hygiene) and #1312 (store counts on the dashboard). Until they do, only the Apple parts apply.

Rule of thumb: a store ships dark. With no credential, its routes answer `503 {"error": "store_disabled"}`, and turning it on is only ever "add the secret, restart".

## 1. Registering a new app

### 1a. The registry entry (`config/apps.yml`)

Add one block under `apps:`. The id is what the client sends as `X-App-ID`, lowercase.

```yaml
apps:
  myapp:
    dir: myapp                     # config/remote/myapp/ holds its served config
    label: My App                  # short admin label
    display_name: My App           # the name a person reads (push copy, admin)
    platforms: [ios, android]      # informational
    bundle_id: com.weirtech.myapp  # Apple bundle id; also the version-gate key
    anonymous_accounts: true       # /auth/anonymous may mint for it
    stores:                        # only for stores other than Apple
      google_play:
        package_name: com.weirtech.myapp
        products:                  # Play product id: the Apple product id it equals
          myapp_monthly: com.weirtech.myapp.sub.monthly
      amazon:
        package_name: com.weirtech.myapp
        products:                  # Amazon SKU: the Apple product id it equals
          myapp.monthly: com.weirtech.myapp.sub.monthly
```

Leave out `tier_app` and `legacy_unnamespaced`. Shoulder Surf is the only app that has either, and both are permanent for it. Set `country_only_geo: true` only if the app must keep nothing finer than the IP country.

### 1b. How the app is paid for

Pick exactly one:

- **Its own plan** (Tech Rehearsal's model). List the plan products and the plan each grants, plus a budget:
  ```yaml
      entitlement_products:
        com.weirtech.myapp.sub.monthly: paid
      budget:
        enabled: true
        shape: entitlement
        monthly_cost_limit_usd: {free: 5.0, paid: 25.0}
        own_account_meter: true
  ```
  This is the only kind a Google Play or Amazon purchase can grant today.
- **Client gated** (N-400's model): `purchase_ledger: true`. Purchases are recorded in `app_purchases` and never granted by GP. The app decides.
- **Shoulder Surf's tiers**: the products live on the tier in `config/tiers.yml` (`storekit_product_id` and friends). Google Play and Amazon purchases of a tier product are verified but NOT granted, and stay unacknowledged so Google refunds them after three days. Granting a tier from another store is Scott's call, not config.

A store product id only grants something through the `products:` map in 1a, which points it at an Apple product id. An unlisted product grants nothing (`reason: unknown_product`).

### 1c. Prices and commission

- **List prices** for the tier app go under `tier_prices_usd` on that app (Shoulder Surf: `plus: 9.99`, `pro: 14.99`). They drive MRR bookkeeping only. What a person actually paid always comes from the store's own transaction.
- **Commission** is per store, at the top of `apps.yml`:
  ```yaml
  stores:
    apple:
      net_factor: 0.85      # we keep 85%, a 15% commission
    google_play:
      net_factor: 0.85      # set from the Play Console's actual rate
    amazon:
      net_factor: 0.80      # set from the Amazon account's actual rate
  ```
  Leave a store's `net_factor` unset until the account's real rate is checked. Unset means the dashboard shows gross only (`mrr_recognized_net_usd: null`), never a guessed net. Valid values are above 0 and at most 1.

### 1d. After the change

1. Add the app's served config under `config/remote/<dir>/`.
2. Deploy, then sync the config overlay as usual. A registry change is a bundle change, and the overlay must match it.
3. Check `GET /webhooks/admin/apps` (admin key). The new app should list its `display_name`, `bundle_id`, `platforms` and `stores`.

## 2. Turning on Google Play

### 2a. In Google Cloud and the Play Console

1. Create a service account in the Google Cloud project linked to the Play Console, and download a JSON key.
2. Play Console, Users and permissions: invite the service account email and grant it access to the app, with "View financial data" and "Manage orders and subscriptions".
3. Pub/Sub: create a topic. Give `google-play-developer-notifications@system.gserviceaccount.com` the Publisher role on it.
4. Pub/Sub: create a **push** subscription on that topic:
   - Endpoint: `https://cz.shouldersurf.com/v1/stores/google_play/notifications`
   - Enable authentication with a service account (it can be the one from step 1, or a dedicated one). Note its email.
   - Audience: set one explicitly, for example `https://cz.shouldersurf.com/v1/stores/google_play/notifications`, and note it.
5. Play Console, Monetization setup: paste the topic name under Real-time developer notifications. Don't send the test notification yet: until 2b is done GP answers it `503 store_disabled`.

Docs:
- https://developers.google.com/android-publisher/api-ref/rest/v3/purchases.subscriptionsv2/get
- https://developer.android.com/google/play/billing/rtdn-reference
- https://cloud.google.com/pubsub/docs/authenticate-push-subscriptions

### 2b. In GhostPour

| Setting (env) | Secret Manager name | What |
|---|---|---|
| `CZ_GOOGLE_PLAY_SERVICE_ACCOUNT_JSON_B64` | `google-play-service-account-json-b64` | The JSON key from 2a step 1, base64 encoded. The only secret. |
| `CZ_GOOGLE_PLAY_RTDN_AUDIENCE` | (env, not a secret) | The audience from 2a step 4 |
| `CZ_GOOGLE_PLAY_RTDN_SERVICE_ACCOUNT` | (env, not a secret) | The push subscription's service account email |

1. Provision the secret in Secret Manager under that name. The `CZ_...` to secret-name mapping ships with #1293. Without it, put the value in `.env.prod` instead.
2. Put the two env values in `.env.prod`.
3. Restart.
4. Check `GET /webhooks/admin/stores`. `google_play` should read `configured: true` and `notifications_configured: true`.
5. Now go back to Play Console, Monetization setup, and send the test notification. GP answers 200 with `{"status": "received", "action": "test"}`.

Notifications are refused (401) unless the push token's issuer is Google, the audience matches, and the email matches and is verified. With the audience or email unset, notifications stay off even when verification is on.

### 2c. The client

- Verify each purchase with `POST /v1/stores/google_play/verify`, with body `{"token": <purchaseToken>, "package_name": ..., "product_id": ..., "kind": "subscription" | "one_time"}`.
- Set `obfuscatedAccountId` to the GP user id on every purchase. That's how a notification finds the account when it beats the client, just like Apple's `appAccountToken`.
- GP acknowledges a purchase only after it grants something. The response says `granted` and why not, so the client should compare it.

## 3. Turning on Amazon Appstore

### 3a. In the Amazon developer console

1. Shared Key page: copy the RVS shared secret.
2. Real-time notifications: note the SNS topic ARN Amazon gives the app. Don't register GP's endpoint yet: until 3b is done GP answers `503 store_disabled`, and with no ARN set it answers 401, so the SubscriptionConfirmation would be lost.

Docs:
- https://developer.amazon.com/docs/in-app-purchasing/iap-rvs-for-android-apps.html
- https://developer.amazon.com/docs/in-app-purchasing/real-time-notifications.html

### 3b. In GhostPour

| Setting (env) | Secret Manager name | What |
|---|---|---|
| `CZ_AMAZON_RVS_SHARED_SECRET` | `amazon-rvs-shared-secret` | The shared secret. The only secret. |
| `CZ_AMAZON_RTN_TOPIC_ARNS` | (env) | Comma-separated SNS topic ARNs to accept |
| `CZ_AMAZON_RVS_SANDBOX` | (env) | `true` only for the RVS sandbox while testing |

1. Provision the secret (mapping ships with #1293).
2. Set the env values.
3. Restart.
4. Check `GET /webhooks/admin/stores`. `amazon` should read `configured: true` and `notifications_configured: true`, and `sandbox` should match.

The secret sits in the RVS URL path. #1301 keeps it out of every log line (request lines, extras and tracebacks), so don't turn Amazon on without #1301.

### 3c. Registering the endpoint (after 3b)

1. In the Amazon developer console, subscribe the endpoint `https://cz.shouldersurf.com/v1/stores/amazon/notifications` to the topic from 3a step 2.
2. SNS sends a SubscriptionConfirmation first. GP logs it with the token and does NOT follow the URL on its own. The log line is `amazon_rtn_subscription_confirmation topic=... token=...`. Paste that token into the Amazon developer console within 48 hours.

### 3d. The client

Verify with `POST /v1/stores/amazon/verify`, body `{"token": <receiptId>, "store_user_id": <Amazon userId>, "package_name": ..., "product_id": ...}`. An Amazon notification can't name a GP account, so the client's verify is what binds the purchase.

## 4. Seeing it on the dashboard

- `GET /webhooks/admin/stores` shows each store's `configured`, `notifications_configured` and `apps`.
- The Subscriptions truth (#1312) has two fields:
  - `by_store[]` carries per store and app `subscriptions` and every headline count under the headline's own name and rule (`paying_now`, `trialing_auto_renew_on`, `trialing_cancelled`, `on_offer`, `trials_lapsed`, `billing_retry`, `lapsed_other`), plus `active_unpriced`, the summary `trialing` (auto-renew on) and `lapsed` (trials_lapsed plus lapsed_other), `mrr_recognized_usd`, `mrr_recognized_net_usd` and `net_factor`. A store not selling yet shows a zero row.
  - `app_plans_by_store[]` carries `active_production` and `total` per store and app.
- Users `channel` gains `play`, `play_testing`, `amazon` and `amazon_testing`.

## 5. Sign-in for Android and Fire TV

Android and Fire TV have no Sign in with Apple. Two more providers mint the same GP access and refresh tokens as `/auth/apple`. Each one is dark per app: until the app lists its client ids in apps.yml, the route answers `403 sign_in_not_offered` and calls nobody. Client ids are public values, not secrets, so they live in the registry and nothing goes into Secret Manager.

```yaml
apps:
  n400:
    sign_in:
      google:
        client_ids: [1234-abc.apps.googleusercontent.com]
      amazon:
        client_ids: [amzn1.application-oa2-client.0123456789abcdef]
```

After editing, deploy and sync the overlay as in 1d. A Google account is stored as `google:<sub>`, an Amazon one as `amazon:<user_id>`, with `users.auth_provider` saying which. Neither can collide with an Apple or anonymous account. The same person on iOS and Android is two accounts for now; linking is a proposal in `docs/proposals/account-linking.md` and is Scott's call.

### 5a. Google Sign-In

1. Google Cloud console, APIs and Services, Credentials: create an OAuth client of type **Web application**. Its client id is the one GP checks.
2. Create an **Android** OAuth client too, with the app's package name and its signing certificate SHA-1 (the Play App Signing key for store builds, plus the debug key for local builds). Android needs it to issue tokens, but GP never sees it.
3. In the app, request a Google ID token through Credential Manager with the **web** client id as the server client id. The token's `aud` is then the web client id.
4. Put the web client id under `sign_in.google.client_ids`, deploy, sync.
5. The client posts `POST /auth/google` with `{"id_token": ..., "anonymous_token": <optional>, "full_name": <optional>}`.

GP checks the signature against Google's keys, `aud`, `iss` and `exp`, and keys the account on `sub`. The email is kept only when Google says it's verified.

Docs:
- https://developer.android.com/identity/sign-in/credential-manager-siwg
- https://developers.google.com/identity/gsi/web/guides/verify-google-id-token

### 5b. Login with Amazon (Fire TV)

1. Amazon developer console, Login with Amazon: create a security profile, then under Android/Kindle settings add the app's package name and signature to get the API key the app embeds.
2. Copy the security profile's **client id** (it starts `amzn1.application-oa2-client.`). That's what GP checks against tokeninfo's `aud`.
3. In the app, sign in with the LWA SDK, asking for the `profile` scope if a name and email are wanted, and get the access token.
4. Put the client id under `sign_in.amazon.client_ids`, deploy, sync.
5. The client posts `POST /auth/amazon` with `{"access_token": ..., "anonymous_token": <optional>, "full_name": <optional>}`.

GP calls Amazon's tokeninfo (the `aud` must match) and then the profile endpoint for `user_id`, which is the account key. The token never reaches a GP log or response.

Docs:
- https://developer.amazon.com/docs/login-with-amazon/obtain-customer-profile.html
- https://developer.amazon.com/docs/login-with-amazon/register-android.html

## What still needs a decision

- Granting Shoulder Surf tiers or unlocks from Google Play or Amazon.
- Google Play and Amazon commission rates (`net_factor`).
- Account linking across providers (`docs/proposals/account-linking.md`).
- Whether a non-Apple sale should write `subscription_status`. Today it doesn't, so it never counts in the headline MRR.
