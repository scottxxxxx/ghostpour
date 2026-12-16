"""Application Settings — pydantic-settings shape.

Resolution order for each field (when not provided programmatically):
1. Environment variable (`CZ_<FIELD>` per `env_prefix` below).
2. `.env` file in cwd (loaded by pydantic-settings automatically).
3. **Secret Manager fallback** for fields listed in
   `_SECRET_MANAGER_MAPPINGS` — runs at `get_settings()` time before
   pydantic builds the instance. Lets `.env.prod` ship without
   plaintext secrets once the operator has provisioned the SM
   counterparts. The mapping is `CZ_FOO` → secret name `foo` (lower-
   kebab) by default; override on a case-by-case basis.

Field defaults are still required so pydantic's required-field
validation passes when a secret is absent in BOTH env AND SM (i.e.
local dev test runs where neither is wired). For required fields like
`jwt_secret`, the .env in tests still has to carry a value — same as
before.
"""

from __future__ import annotations

import os
from functools import lru_cache

from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    # JWT
    jwt_secret: str
    jwt_algorithm: str = "HS256"
    jwt_access_token_expire_minutes: int = 60
    jwt_refresh_token_expire_days: int = 30

    # Apple Sign In
    apple_bundle_id: str = "com.example.myapp"

    # App Store Server API (outbound, JWT-signed) — used to verify transactions
    # at signup and to reconcile subscription state against Apple's truth. All
    # blank by default → the client and the reconciliation sweep stay DORMANT
    # until the key is provisioned (no behavior change, no failures).
    app_store_issuer_id: str = ""           # ASC API issuer id (UUID)
    app_store_key_id: str = ""              # ASC API key id
    app_store_private_key_b64: str = ""     # base64 of the .p8 EC private key
    app_store_environment: str = "Sandbox"  # Sandbox (TestFlight) | Production
    # The single bundle id the App Store Server API JWT `bid` claim must carry.
    # apple_bundle_id can be a comma-joined list (this gateway serves several
    # apps); the Server API needs ONE — the app that owns the subscriptions.
    # Blank => fall back to the first entry of apple_bundle_id.
    app_store_bundle_id: str = ""
    subscription_reconcile_enabled: bool = False
    subscription_reconcile_interval_seconds: int = 21600  # 6h

    # Google Play (app/services/stores/google_play.py). DARK by default: with
    # no service account the verify endpoint and the RTDN push endpoint answer
    # 503 store_disabled and touch nothing. The key is the service account's
    # JSON key file, base64-encoded (same convention as the .p8 above); the
    # account needs the Play Console permission to view financial data.
    google_play_service_account_json_b64: str = ""
    # Real-time developer notifications arrive as Pub/Sub PUSH requests that
    # carry a Google-signed OIDC token. Both must be set or the push endpoint
    # stays disabled even with the key above: an unauthenticated push
    # endpoint would let anyone post a "purchase".
    google_play_rtdn_audience: str = ""          # the push subscription's audience
    google_play_rtdn_service_account: str = ""   # the push subscription's service account email

    # Amazon Appstore, Fire TV and Fire tablets (app/services/stores/amazon.py).
    # DARK by default: with no shared secret the verify and notification
    # endpoints answer 503 store_disabled. The secret is the Developer
    # Console's Shared Key; it travels in the RVS URL path, so it is never
    # logged. Sandbox points RVS at Amazon's cloud sandbox.
    amazon_rvs_shared_secret: str = ""
    amazon_rvs_sandbox: bool = False
    # Real-Time Notifications arrive over SNS. Only these topic ARNs are
    # accepted (comma-joined); empty keeps the notification endpoint
    # disabled, because a valid SNS signature only proves AWS sent it, not
    # that it came from OUR topic.
    amazon_rtn_topic_arns: str = ""

    # App Store CONNECT API key — for minting subscription offer codes.
    # DISTINCT from the App Store Server API key above: that one is an In-App
    # Purchase key (signs storekit Server API calls); minting offer codes is the
    # App Store Connect API (api.appstoreconnect.apple.com), which needs a team
    # key (Admin/App Manager role, AuthKey_*.p8). Blank by default → the minting
    # client stays DORMANT until the key is provisioned.
    asc_connect_issuer_id: str = ""          # Connect API issuer id (UUID)
    asc_connect_key_id: str = ""             # Connect API key id
    asc_connect_private_key_b64: str = ""    # base64 of the .p8 EC private key

    # Sign in with Apple key — mints the client secret for Apple's
    # /auth/token + /auth/revoke (account deletion, 5.1.1(v)). A DEDICATED
    # SIWA-capability .p8 from App Store Connect Keys, distinct from both
    # Apple keys above. Blank => revocation is skipped on delete (the data
    # purge still runs).
    siwa_team_id: str = ""                   # Apple developer team id
    siwa_key_id: str = ""                    # SIWA key id
    siwa_private_key_b64: str = ""           # base64 of the .p8 EC private key
    # Tech Rehearsal's own Sign in with Apple key (2026-10-18). TR's App ID is
    # its own SIWA primary, not grouped under SS, and Apple only accepts a
    # client secret from a key configured for that App ID. Same team id.
    tr_siwa_key_id: str = ""
    tr_siwa_private_key_b64: str = ""

    # APNs push key — "your file is ready" when the user force-quit the app
    # (SS contract 2026-09-05). A DEDICATED Apple Push Notifications .p8
    # from the Developer portal, distinct from the three Apple keys above;
    # one key serves both the sandbox and production hosts. Blank => the
    # sender stays DORMANT: registration still stores tokens, nothing is
    # ever sent, nothing errors.
    apns_team_id: str = ""                   # Apple developer team id
    apns_key_id: str = ""                    # APNs key id
    apns_private_key_b64: str = ""           # base64 of the .p8 EC private key

    # Account-delete dry-run window (App Review video recording): while
    # the current UTC time is BEFORE this ISO-8601 timestamp, SS-scoped
    # deletes return the production 200 shape but purge nothing, revoke
    # nothing, and emit nothing. Hard expiry by design — the endpoint
    # reverts to real deletion on its own; a malformed value counts as
    # inactive (fail-safe to REAL deletion). Blank = off.
    account_delete_dryrun_until: str = ""

    # Whale alert (docs/decisions/cost-and-limits.md, 2026-07-25): ops
    # email when any user's month-to-date provider cost crosses this.
    # 0 disables. Not a user-facing cap.
    cost_alert_threshold_usd: float = 10.0
    # Grace window before the assn_unmatched alert fires. Apple's server
    # notification routinely lands seconds BEFORE the client's
    # verify-receipt (live-measured 17s on the 2026-07-27 production
    # offer-code test), so alerting inline made every healthy redemption
    # email a false orphan. 0 alerts immediately.
    assn_unmatched_grace_seconds: int = 120
    # Subscriber welcome letter (2026-07-28). Ships dark: flipped on in
    # prod env after Scott's final verification pass. Sender must live on
    # the Resend-verified domain (mail.shouldersurf.com today).
    welcome_email_enabled: bool = False
    welcome_email_delay_seconds: int = 3600
    welcome_email_from: str = "Shoulder Surf <noreply@mail.shouldersurf.com>"
    welcome_email_reply_to: str = "Scott <scott@shouldersurf.com>"

    # Provider API Keys
    openai_api_key: str = ""
    anthropic_api_key: str = ""
    # The automation tier (test harnesses) spends on this key instead, so test
    # rounds bill their own capped workspace (app/services/key_scope.py).
    anthropic_test_api_key: str = ""
    google_api_key: str = ""
    xai_api_key: str = ""
    deepseek_api_key: str = ""
    kimi_api_key: str = ""
    qwen_api_key: str = ""
    openrouter_api_key: str = ""  # Used by Context Quilt worker
    # TypeSafe (Jev): typed judgments only (yes/no, pick one, score), no
    # generation. A NEW PROCESSOR for whatever text we send it, so callers
    # send the narrowest state a question needs and nothing else.
    typesafe_api_key: str = ""
    # off | shadow | primary.
    #   shadow   Jev runs BESIDE the Haiku judge and only the agreement is
    #            recorded. It never changes a turn and never waits on Jev.
    #   primary  Jev decides. Haiku answers instead whenever Jev errors,
    #            times out or is not confident, and after more than two Jev
    #            failures in a row Jev is skipped entirely for a cooldown.
    # Anything but off sends real user replies to TypeSafe, so the default
    # is off and the switch is Scott's.
    typesafe_mode: str = "off"

    # Admin
    admin_key: str = ""

    # SonidoTV usage tab (2026-12-16). GP reads SonidoTV's stats over the
    # proxy-tier network only; the edge 404s /internal/ publicly (Bifrost).
    # Unset token = the tab says "not connected" and GP never calls out.
    sonidotv_stats_url: str = "http://sonidotv_backend:4000"
    sonidotv_stats_token: str = ""

    # Cert pin manifest signing (proposal in
    # /Users/scottguida/ShoulderSurf/docs/CERT_PINNING_PROPOSAL.md).
    # 32-byte Ed25519 private key, raw bytes encoded base64. Used by
    # app/services/cert_pin_signing.py to sign the JSON manifest served
    # at GET /v1/config/cert-pins. iOS bakes in the matching public key
    # and verifies the signature on every fetch.
    #
    # Generation, custody, and rotation:
    #   - Generated locally on a trusted operator machine with
    #     `openssl genpkey -algorithm Ed25519`, never in CI, never in a
    #     shared environment.
    #   - Stored in GCP Secret Manager as `cert-pin-signing-key-raw-b64`
    #     (mapped below); .env mirror for local dev only.
    #   - The key NEVER lands in this repo. .env is gitignored and a
    #     belt-and-suspenders pattern in .gitignore excludes any file
    #     matching `*signing_private*` in case of accidental copy.
    #   - Rotation is rare (years). When rotated, iOS ships the next
    #     public key in an app release first (both keys baked in for
    #     the transition window), THEN we cut over server-side signing
    #     to the new key, so old installs keep verifying during the
    #     transition.
    cert_pin_signing_key_raw_b64: str = ""

    # Hostname the auto-republish task probes for the live TLS chain.
    # Defaults to prod so the local dev image stays a no-op (cert_pin_self_host
    # is only meaningful when paired with a configured signing key). Override
    # via CZ_CERT_PIN_SELF_HOST for staging.
    cert_pin_self_host: str = "cz.shouldersurf.com"

    # Every host iOS pins, comma separated. The manifest is the UNION of
    # their chains, because they do NOT all present the same one: on
    # 2026-08-22 cz and api were already on Let's Encrypt's YE2
    # intermediate while share, issued that morning mid-rotation, was
    # still on YE1. Probing one host and publishing its pins would have
    # dropped the other's intermediate and quietly demoted it to a
    # roots-only match. Empty falls back to `cert_pin_self_host`, so a
    # deployment that sets nothing behaves exactly as before.
    cert_pin_hosts: str = ""

    @property
    def cert_pin_host_list(self) -> list[str]:
        raw = [h.strip() for h in (self.cert_pin_hosts or "").split(",")]
        hosts = [h for h in raw if h]
        return hosts or ([self.cert_pin_self_host] if self.cert_pin_self_host else [])

    # Context Quilt integration
    cq_base_url: str = ""              # e.g., "https://cq.example.com"
    # ⚠ NO DEFAULT ON PURPOSE. This was the literal "cloudzap" until
    # 2026-09-17, and that string asserted something that has never been
    # true: CQ's `applications.app_id` is a uuid column, so a non-UUID
    # client_id makes asyncpg raise INSIDE their fetch, the request takes
    # their outer exception arm, and it never reaches verify_password or
    # their failure counter. GP would then fall back to X-App-ID forever
    # with nothing raised on either side: their counter never increments,
    # and our own cooldown keys on 400/401/403 so it never fires either.
    # Silent in both directions, and only reachable through a dropped env
    # var, which is the case nobody tests. Empty instead, so the startup
    # check in main.py can say so out loud. A default value is an
    # assertion nobody reviews.
    cq_app_id: str = ""                # Default CQ app identity (ShoulderSurf rides this)
    cq_client_secret: str = ""         # Client secret for CQ JWT auth (empty = use X-App-ID fallback)
    # Per-app CQ identity: a second CQ app (Tech Rehearsal) rides GP under its
    # own CQ app_id + secret so CQ loads the right schema. app_id is set in
    # apps.yml (apps.techrehearsal.cq); the secret resolves here. Empty until
    # CQ provisions it. See app/services/context_quilt.py _cq_identity().
    tr_cq_client_secret: str = ""
    # ShoulderSurf's own CQ identity (apps.shouldersurf.cq in apps.yml),
    # moving SS off the shared default cq_app_id so CQ resolves the SS
    # schema/prompt instead of the universal fallback. Same resolution
    # path as tr_cq_client_secret.
    ss_cq_client_secret: str = ""

    # GeoIP: paths to the local .mmdb files (sapics/ip-location-db dbip-city,
    # pulled from GitHub Releases). sapics splits IPv4/IPv6 into two files, so
    # we keep both and route by IP family at lookup time. Geo is disabled
    # (returns null) until the files are present. See app/services/geoip.py.
    geoip_db_path: str = "data/geo/dbip-city-ipv4.mmdb"
    geoip_db_ipv6_path: str = "data/geo/dbip-city-ipv6.mmdb"
    # Max wait for CQ recall (ms). 500 ratified 2026-07-18: CQ renders are
    # bimodal (35-60ms fast mode, 140-190ms slow mode on entity-rich
    # follow-up texts, ~3 in 8 runs), so 200 regularly ate follow-up turns
    # as chats grow. 500 was chosen next and held until 2026-08-27, when
    # the degrade data said it was the binding constraint rather than the
    # headroom it was meant to be: over the 3 days since #790 made
    # degrades visible, every single degrade was a TIMEOUT on a FULL-scope
    # recall, and on 08-27 full-scope ran 5 ok / 4 degraded (44%) against
    # 16 ok / 0 degraded for the People-scoped lane. CQ measured the
    # matching request server-side at 740ms, so the work completed and we
    # abandoned it; full scope is the minority of traffic and carried
    # 100% of the failures. Scott raised it to 1500 to see whether those
    # turns come back rather than to hide the slow mode: CQ is still
    # hunting the traversal cost (53ms at 6 matched entities, 327ms at
    # 17), and if their p99 drops this becomes generous again, which is
    # the right way around. The cost of the raise is latency on the
    # failing turns only: a recall that would have degraded at 500ms now
    # holds the answer up to 1500ms before proceeding memory-blind.
    # Prod overrides via CZ_CQ_RECALL_TIMEOUT_MS in .env.prod — keep the
    # two in agreement (raised there in the same change).
    cq_recall_timeout_ms: int = 1500
    # How many proxies sit in front of GP (NPM only, 2026-12-08). The client
    # IP is X-Real-IP, else this many X-Forwarded-For entries from the right.
    # 0 trusts no forwarding header. See app/services/client_ip.py.
    trusted_proxy_hops: int = 1
    # Below this many chars of MATERIAL (summary/analysis lanes only, never
    # chat), do not inject a recall block at all. The incident turn had 608
    # chars of transcript against a 2261-char context block, so the context
    # was 3.7x the thing it was asked to summarize. 0 disables the gate.
    #
    # 900 is deliberately more conservative than CQ's measured 1200 (which
    # covers 25% of the lane at 96% zero-yield vs 22% at 97%). CQ priced
    # the difference exactly: the 900-1200 band is TEN calls in 30 days,
    # 2.8% of the lane, eight of which produced nothing. So moving this
    # dial to 1200 buys coverage of ~2 real turns a month and costs the
    # memory continuity of ~10. Two reasons for starting low:
    # the smallest material that produced a genuine summary in sampled
    # traffic was 963, and CQ flagged that their calibration proxy is
    # EXTRACTION yield rather than "a summary was impossible". Raising a
    # floor later is easy; explaining lost continuity is not. Re-derive
    # from measured recital events once the response-side detector has run.
    cq_recall_min_material_chars: int = 900
    # The rundown dossier is the deliberate heavyweight path (user asked
    # for everything; the turn runs a minute regardless) — reusing the
    # 200ms recall budget starved it on a cold cache (live 2026-07-16
    # 15:06Z: dossier timeout, then the recall fallback timed out too,
    # turn answered memory-blind).
    cq_dossier_timeout_ms: int = 5000
    # Correction lane (Context Flow Contract item 9). DARK until CQ's
    # worker handler for interaction_type=correction is live — shipping
    # first would bounce corrections at their ingest gate and lose them
    # (their never-lose-a-memory rule). Flip: CZ_CQ_CORRECTIONS_ENABLED=true
    # in the prod env + restart, on CQ's go signal.
    cq_corrections_enabled: bool = False
    # Completion lane (contract item 10): 'that blocker is done' said
    # in chat closes it through the tap-to-complete pipe. CQ's worker
    # half is live dark; flip on their go. Separate flag — each lane
    # flips on its own signal.
    cq_completions_enabled: bool = False
    # Render-time "(you)" suffix sanitizer in the CQ recall context.
    # Historical patches stored "Name (you)" forms that the LLM would echo
    # back. CQ #43 (extraction voice rules) and #93 (self-typed-patch voice
    # + owner stripping) tightened the upstream extraction so new patches
    # use second-person "You" natively. The render-time regex should be
    # retiring; this flag lets a canary build run without it to confirm.
    # Default false (sanitizer ON) — matches today's behavior. Flip to
    # true on a single canary deploy to see whether unsanitized recall
    # produces grammatical output.
    cq_disable_you_suffix_sanitizer: bool = False

    # Database
    database_url: str = "sqlite+aiosqlite:///./data/ghostpour.db"

    # Pricing
    pricing_source_url: str = (
        "https://raw.githubusercontent.com/BerriAI/litellm/main/"
        "model_prices_and_context_window.json"
    )
    pricing_refresh_seconds: int = 86400  # 24 hours

    # Critical-failure alerting (operator-facing email alerts).
    # Sender address must be on a domain verified in Resend with DKIM/SPF.
    # The address itself isn't a secret; the Resend API key is (already
    # in CZ_RESEND_API_KEY / Secret Manager).
    alert_email_from: str = "alerts@noreply.invalid"

    # Captions/STT transcript cleanup feature flag. When true, requests
    # that carry transcript_source="ocr_captions" (and in the future
    # "speech_to_text") on the report POST or /v1/chat analysis call
    # will trigger an LLM cleanup pass before the main call runs. The
    # cleaned transcript is persisted alongside the report and returned
    # to iOS as the optional `cleaned_transcript` response field. When
    # false (default), cleanup is silently skipped and iOS falls back
    # to its raw transcript. Set CZ_CAPTIONS_CLEANUP_ENABLED=true to flip.
    captions_cleanup_enabled: bool = False

    # Debug
    verbose_logging: bool = False       # Log full request/response bodies (set CZ_VERBOSE_LOGGING=true)

    # Config file paths
    tier_config_path: str = "config/tiers.yml"
    feature_config_path: str = "config/features.yml"
    provider_config_path: str = "config/providers.yml"
    # Provider health probe daemon. Periodically pings managed providers
    # so we get paged the moment a key revokes or budget runs out, instead
    # of finding out when iOS starts seeing failed chats. Anthropic uses
    # /v1/messages/count_tokens (free, validates auth without burning
    # tokens). OpenRouter uses the existing /v1/auth/key balance API.
    # OpenAI uses a tiny chat completion only if a key is configured.
    # See app/services/provider_health.py.
    provider_health_check_interval_seconds: int = 900  # 15 minutes
    # OpenRouter alert threshold. When `remaining_usd` (limit - used) drops
    # below this, fire provider_budget_exhausted. 1.00 USD by default gives
    # ~ a day's headroom at our current burn rate before total exhaustion.
    openrouter_low_balance_threshold_usd: float = 1.00

    # Allocation reset sweep daemon. lazy_reset_if_due only fires on the
    # usage path, so a user who never makes a request after their reset
    # date keeps a stale monthly_used_usd counter — which the Overview
    # allocation-alert panel reads directly, producing a permanent false
    # alert. This daemon applies the same lazy reset to all due users on a
    # cadence so inactive users get reset at the period boundary too.
    # See app/services/allocation_reset_sweep.py.
    allocation_reset_sweep_interval_seconds: int = 3600  # 1 hour
    # Poisoned-config-cache alerting. Hourly is plenty: the condition
    # persists until the app is updated, so there is nothing to miss by
    # checking slowly, and the thresholds already require hours of history.
    config_stall_sweep_interval_seconds: int = 3600  # 1 hour

    # Per-app version registry served by GET /v1/app/version. Keyed by
    # bundle id. Missing file is non-fatal (endpoint just 404s on every
    # bundle); see app/services/app_version.py.
    app_versions_path: str = "config/app-versions.yml"

    model_config = {"env_prefix": "CZ_", "env_file": ".env", "extra": "ignore"}


# Map of CZ_<env var> → Secret Manager secret name. When the env var is
# absent (or empty) at startup, `_ensure_secrets_in_env()` fetches from
# SM and sets os.environ so pydantic Settings loads the value normally.
#
# Adding a secret here is the FIRST step of migrating it from
# .env.prod plaintext to SM:
#   1. Add a row here.
#   2. Provision the secret in SM (runbook in ghostpour-ops).
#   3. Remove the corresponding line from .env.prod on the VM.
#   4. Restart the container — startup will fetch from SM.
#
# Don't add CZ_GCP_PROJECT or other config-style vars here — those
# aren't secrets, they're configuration that's safe in env.
_SECRET_MANAGER_MAPPINGS: dict[str, str] = {
    "CZ_JWT_SECRET": "jwt-secret",
    "CZ_ANTHROPIC_TEST_API_KEY": "anthropic-test-api-key",
    "CZ_ADMIN_KEY": "admin-key",
    "CZ_ANTHROPIC_API_KEY": "anthropic-api-key",
    "CZ_OPENAI_API_KEY": "openai-api-key",
    "CZ_OPENROUTER_API_KEY": "openrouter-api-key",
    "CZ_GOOGLE_API_KEY": "google-api-key",
    "CZ_XAI_API_KEY": "xai-api-key",
    "CZ_DEEPSEEK_API_KEY": "deepseek-api-key",
    "CZ_KIMI_API_KEY": "kimi-api-key",
    "CZ_QWEN_API_KEY": "qwen-api-key",
    "CZ_TYPESAFE_API_KEY": "typesafe-api-key",
    "CZ_CQ_CLIENT_SECRET": "cq-client-secret",
    "CZ_TR_CQ_CLIENT_SECRET": "tr-cq-client-secret",
    "CZ_SS_CQ_CLIENT_SECRET": "ss-cq-client-secret",
    "CZ_CERT_PIN_SIGNING_KEY_RAW_B64": "cert-pin-signing-key-raw-b64",
    "CZ_APP_STORE_PRIVATE_KEY_B64": "app-store-private-key-b64",
    "CZ_ASC_CONNECT_PRIVATE_KEY_B64": "asc-connect-private-key-b64",
    # The APNs signing key. Note the ID and team id are deliberately NOT
    # here: they are identifiers rather than secrets, so they live in env
    # like any other config, per the note above this table.
    "CZ_APNS_PRIVATE_KEY_B64": "apns-private-key-b64",
    # The Sign in with Apple key (account deletion revokes the Apple token,
    # 5.1.1(v)). Unmapped until 2026-09-24, so revocation stayed dormant in
    # prod. Key id and team id are identifiers and live in env, like APNs.
    "CZ_SIWA_PRIVATE_KEY_B64": "siwa-private-key-b64",
    "CZ_TR_SIWA_PRIVATE_KEY_B64": "tr-siwa-private-key-b64",
    # Store credentials (2026-12-08). Both stores stay dark until these
    # exist; the audience, service account email, topic ARNs and sandbox
    # flag are identifiers and live in env. docs/adding-an-app-or-store.md.
    "CZ_GOOGLE_PLAY_SERVICE_ACCOUNT_JSON_B64": "google-play-service-account-json-b64",
    "CZ_AMAZON_RVS_SHARED_SECRET": "amazon-rvs-shared-secret",
}


def _ensure_secrets_in_env() -> None:
    """Fill os.environ from Secret Manager for any mapping that's
    currently empty. Called once before Settings instantiation. Idempotent.

    Calls into `app.secrets.get_secret`, which itself prefers env over
    SM — so this loop is a no-op for any secret already wired in env.
    The whole point is to let `.env.prod` ship without these values
    (or with empty strings for them) and let SM fill in.

    Logs a structured INFO line (`secret_filled_from_sm`) for each secret
    that was filled from SM. Operators who migrated a secret from .env.prod
    to SM should expect to see one such line per restart per migrated
    secret — confirms the migration is wired correctly.

    For secrets still pinned in env, this also emits a WARNING
    (`env_shadows_sm`) when the env value differs from the current SM
    value — i.e. a rotated SM value is being shadowed by a stale env
    entry. That's the failure mode where live key rotation appears to
    revert on the next restart; the fix is to clear the env entry so SM
    becomes authoritative. Runbook section "shadow risk".
    """
    # Local import: avoid a circular dep with anything that imports config
    # before app.secrets is available, and keep import cost off the
    # `from app.config import Settings` path until startup.
    import logging
    from app.secrets import get_secret

    log = logging.getLogger(__name__)

    filled: list[str] = []
    env_resident: list[str] = []
    no_value: list[str] = []
    for env_var, secret_name in _SECRET_MANAGER_MAPPINGS.items():
        existing = os.environ.get(env_var, "").strip()
        if existing:
            env_resident.append(secret_name)
            # Env wins over SM at startup (pydantic reads env directly), so
            # a rotated Secret Manager value silently loses to a stale value
            # left in `.env`/.env.prod. That's the "shadow trap": a live key
            # rotation via /admin/update-key writes the new value to SM and
            # to process memory, then the next restart reloads the OLD env
            # value and the rotation appears to revert. Consult SM read-only
            # and warn loudly when the two diverge so the operator knows to
            # clear the env entry. We never log the values, only lengths.
            shadowed = get_secret(secret_name)
            if shadowed and shadowed != existing:
                log.warning(
                    "env_shadows_sm env_var=%s sm_secret=%s env_len=%d "
                    "sm_len=%d — the environment value wins at startup, so "
                    "the rotated Secret Manager value is IGNORED until %s is "
                    "removed from .env/.env.prod. Live key rotation will keep "
                    "appearing to revert on restart until then.",
                    env_var, secret_name, len(existing), len(shadowed), env_var,
                )
            continue
        # Pass env_var=None so get_secret skips the env check (it'd
        # short-circuit to "" anyway since we already know it's empty)
        # and goes straight to SM.
        sm_value = get_secret(secret_name)
        if sm_value:
            filled.append(secret_name)
            os.environ[env_var] = sm_value
            log.info(
                "secret_filled_from_sm env_var=%s sm_secret=%s len=%d",
                env_var, secret_name, len(sm_value),
            )
        else:
            no_value.append(secret_name)

    # One line of ground truth per boot — secret NAMES only, never values.
    # `no_value` is expected for BYOK-only provider keys; anything else
    # listed there means the secret is missing from both env and SM.
    log.info(
        "secret_resolution_summary filled_from_sm=[%s] env_resident=[%s] no_value=[%s]",
        ",".join(filled), ",".join(env_resident), ",".join(no_value),
    )


@lru_cache
def get_settings() -> Settings:
    _ensure_secrets_in_env()
    return Settings()
