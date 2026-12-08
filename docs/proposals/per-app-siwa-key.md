# Proposal: a Sign in with Apple key per app, from apps.yml

Status: proposal only, nothing built (dev-platform, 2026-12-08).

## The problem

When an account is deleted, GP revokes the person's Apple tokens (App Review 5.1.1(v)). It does this in app/services/siwa_revocation.py:
1. exchange the authorization code at `https://appleid.apple.com/auth/token`
2. POST `/auth/revoke`

Both calls carry a client secret. That secret is an ES256 JWT signed with a Sign in with Apple key: `iss` = team id, `sub` = the app's bundle id, `aud` = appleid.apple.com, and `kid` = the key id.

Which key signs is decided in code:

```python
def _key(app_id):
    if app_id == "techrehearsal":
        return s.tr_siwa_key_id, s.tr_siwa_private_key_b64
    return s.siwa_key_id, s.siwa_private_key_b64
```

`_client_id` already reads the bundle id from apps.yml, so the `sub` is per app. The key is not. Every app other than TR signs with Shoulder Surf's key.

That only works for an app whose App ID is grouped with Shoulder Surf's primary App ID for Sign in with Apple. A new iOS app with its own primary App ID gets every revocation refused by Apple. The person's data is still purged, because revocation is best effort. But the Apple token stays live, and nothing alerts us. TR hit exactly this on 2026-10-18 for the client id, before `_client_id` read apps.yml.

A new app also needs code for its key, twice:
- a branch in `_key`
- two Settings fields in app/config.py, plus a row in the Secret Manager map so the key reaches the env

## Proposal

Name the key in apps.yml and resolve it by name through `app.secrets.get_secret`. That helper already reads env first and Secret Manager second, so no Settings field is needed:

```yaml
apps:
  techrehearsal:
    siwa:
      key_id: ABC123XYZ9                 # an identifier, not a secret (like APNs)
      private_key_secret: tr-siwa-private-key-b64   # Secret Manager name
      private_key_env: CZ_TR_SIWA_PRIVATE_KEY_B64   # env override, optional
```

```python
def _key(app_id):
    spec = (load_apps().get("apps") or {}).get(app_id or "") or {}
    siwa = spec.get("siwa") if isinstance(spec.get("siwa"), dict) else None
    if siwa:
        return (str(siwa.get("key_id") or ""),
                get_secret(siwa.get("private_key_secret") or "",
                           env_var=siwa.get("private_key_env")))
    if app_id == "techrehearsal":          # until TR's entry is in apps.yml
        return s.tr_siwa_key_id, s.tr_siwa_private_key_b64
    return s.siwa_key_id, s.siwa_private_key_b64   # SS, and apps grouped with SS
```

Rules:
1. **An app with no `siwa` block keeps today's behavior** (SS's key). This is correct for apps grouped under SS's primary App ID, so nothing moves for SS, N-400 or I-765.
2. **TR moves to the block with the same secret name** (`tr-siwa-private-key-b64`), so the served key is byte-identical. After a release with the block in place, the `tr_siwa_*` Settings fields and the TR branch can go. That removal is a second, separate step.
3. **`is_configured(app_id)` stays per app,** so an app whose key is named but not provisioned stays dormant, exactly as today.
4. **A key named in apps.yml that can't be read logs `siwa_key_unreadable app=<id>` and revokes nothing.** It never falls back to SS's key, because a secret signed with another App ID's key is always refused. TR's docstring already says this.
5. **Admin visibility:** `/admin/apps` gains `siwa_configured: bool` per app. It's additive and never shows a key id or secret, so a new app that can't revoke is visible before App Review asks.

## What it would take

- siwa_revocation.py: `_key` as above, plus a test per rule. The rule 1 and rule 2 tests are pinned to today's answers for SS, N-400, I-765 and TR.
- apps.yml: TR's `siwa` block (key id from env today; it's an identifier).
- Ops, Scott's step: one Secret Manager secret per new app's .p8. TR's already exists.
- No migration, no wire change, no client change.

## Not decided here

- Whether to also move the team id per app. Today there's one developer team, so no.
- Whether to alert when revocation is refused. A `siwa_revoke: failed` warning is all there is today. An operator alert would be a separate, small change.
- Whether App ID grouping in the Apple developer portal is the better fix for a new app: group it under SS's primary App ID and it needs no key. That's Scott's call per app. This proposal makes either choice config.
