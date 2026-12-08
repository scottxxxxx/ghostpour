import jwt

from app.services.jwks_cache import JWKSCache

APPLE_JWKS_URL = "https://appleid.apple.com/auth/keys"
APPLE_ISSUER = "https://appleid.apple.com"


class AppleAuthVerifier:
    def __init__(self, bundle_id: str):
        # Support comma-separated bundle IDs for multi-app deployments
        ids = [b.strip() for b in bundle_id.split(",") if b.strip()]
        self.bundle_ids = ids if len(ids) > 1 else ids[0]  # str for single, list for multi
        # Bounded key fetching (QA r5, 2026-12-08): see app/services/jwks_cache.py.
        self._jwks = JWKSCache(APPLE_JWKS_URL)

    def verify_identity_token(self, token: str) -> dict:
        """Verify an Apple identity token and return its claims.

        Returns dict with 'sub', 'email', 'email_verified', etc.
        Raises jwt.exceptions.* on invalid/expired tokens. Blocking when the
        key set has to be fetched: call it through asyncio.to_thread.
        """
        claims = jwt.decode(
            token,
            self._jwks.signing_key(token),
            algorithms=["RS256"],
            audience=self.bundle_ids,
            issuer=APPLE_ISSUER,
        )
        return claims
