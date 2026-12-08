"""The x5c chain check refuses what Apple's own library refuses (QA D3,
2026-12-08): an issuer that is not a CA, a leaf or intermediate without
Apple's OIDs, a certificate outside its validity window, and any chain that
is not exactly three certificates. Built from qa-backend's adversarial
tests, which were red on origin/main 30fb0e08. The Apple root is swapped
for a generated one so the structure can be exercised.
"""
import base64
import datetime
import json

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, utils
from cryptography.x509.oid import NameOID

import app.services.apple_notifications as AN

LEAF_OID = AN.APPLE_LEAF_OID
INTER_OID = AN.APPLE_INTERMEDIATE_OID
NOW = datetime.datetime.now(datetime.timezone.utc)
DAY = datetime.timedelta(days=1)


def _cert(subject, issuer, pub, signer, *, ca, oid=None, nbf=-1, naf=365):
    b = (x509.CertificateBuilder()
         .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, subject)]))
         .issuer_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, issuer)]))
         .public_key(pub).serial_number(x509.random_serial_number())
         .not_valid_before(NOW + nbf * DAY).not_valid_after(NOW + naf * DAY)
         .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True))
    if oid is not None:
        b = b.add_extension(x509.UnrecognizedExtension(oid, b"\x05\x00"), critical=False)
    return b.sign(signer, hashes.SHA256())


def _b64u(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _jws(payload, key, chain):
    header = {"alg": "ES256", "x5c": [base64.b64encode(c.public_bytes(serialization.Encoding.DER)).decode()
                                      for c in chain]}
    h, p = _b64u(json.dumps(header).encode()), _b64u(json.dumps(payload).encode())
    r, s = utils.decode_dss_signature(key.sign(f"{h}.{p}".encode(), ec.ECDSA(hashes.SHA256())))
    return f"{h}.{p}.{_b64u(r.to_bytes(32, 'big') + s.to_bytes(32, 'big'))}"


@pytest.fixture
def pki(monkeypatch):
    root_k = ec.generate_private_key(ec.SECP256R1())
    root = _cert("Test Root", "Test Root", root_k.public_key(), root_k, ca=True, nbf=-900)
    monkeypatch.setattr(AN, "_apple_root_ca", root)
    inter_k = ec.generate_private_key(ec.SECP256R1())

    def chain(*, inter_ca=True, inter_oid=INTER_OID, leaf_oid=LEAF_OID, leaf_nbf=-1, leaf_naf=365):
        inter = _cert("Inter", "Test Root", inter_k.public_key(), root_k, ca=inter_ca, oid=inter_oid,
                      nbf=-500)
        leaf_k = ec.generate_private_key(ec.SECP256R1())
        leaf = _cert("Leaf", "Inter", leaf_k.public_key(), inter_k, ca=False, oid=leaf_oid,
                     nbf=leaf_nbf, naf=leaf_naf)
        return leaf_k, [leaf, inter, root]
    return chain, root_k, root


def _verify(key, chain, payload=None):
    return AN.decode_and_verify_jws(_jws(payload or {"bundleId": "com.test.app"}, key, chain),
                                    "com.test.app")


def test_a_well_formed_chain_is_accepted(pki):
    """Control: every check passes on a chain shaped like Apple's."""
    chain, _, _ = pki
    assert _verify(*chain())["bundleId"] == "com.test.app"


def test_a_non_ca_cert_cannot_act_as_the_intermediate(pki):
    chain, _, _ = pki
    with pytest.raises(AN.AppleJWSError, match="not a CA"):
        _verify(*chain(inter_ca=False))


def test_an_end_entity_cert_inserted_as_a_fourth_link_is_refused(pki):
    chain, _, root = pki
    key, (leaf, inter, root_) = chain()
    atk_k = ec.generate_private_key(ec.SECP256R1())
    atk = _cert("Attacker", "Leaf", atk_k.public_key(), key, ca=False, oid=LEAF_OID)
    with pytest.raises(AN.AppleJWSError, match="too long"):
        _verify(atk_k, [atk, leaf, inter, root_])


def test_a_leaf_without_apples_receipt_signing_oid_is_refused(pki):
    chain, _, _ = pki
    with pytest.raises(AN.AppleJWSError, match="receipt signing OID"):
        _verify(*chain(leaf_oid=None))


def test_an_intermediate_without_apples_oid_is_refused(pki):
    chain, _, _ = pki
    with pytest.raises(AN.AppleJWSError, match="intermediate OID"):
        _verify(*chain(inter_oid=None))


def test_an_expired_leaf_is_refused(pki):
    chain, _, _ = pki
    with pytest.raises(AN.AppleJWSError, match="not valid"):
        _verify(*chain(leaf_nbf=-400, leaf_naf=-30))


def test_a_not_yet_valid_leaf_is_refused(pki):
    chain, _, _ = pki
    with pytest.raises(AN.AppleJWSError, match="not valid"):
        _verify(*chain(leaf_nbf=10, leaf_naf=400))


def test_validity_is_judged_at_the_signed_date_like_apples_library(pki):
    """A payload signed while its leaf was valid still verifies after the
    leaf expired, and one signed after expiry does not."""
    chain, _, _ = pki
    key, c = chain(leaf_nbf=-400, leaf_naf=-30)
    signed_then = int((NOW - 100 * DAY).timestamp() * 1000)
    assert _verify(key, c, {"bundleId": "com.test.app", "signedDate": signed_then})
    signed_after = int((NOW - 10 * DAY).timestamp() * 1000)
    with pytest.raises(AN.AppleJWSError, match="not valid"):
        _verify(key, c, {"bundleId": "com.test.app", "signedDate": signed_after})


def test_a_wrong_root_is_still_refused(pki, monkeypatch):
    chain, _, _ = pki
    key, c = chain()
    other = ec.generate_private_key(ec.SECP256R1())
    monkeypatch.setattr(AN, "_apple_root_ca", _cert("x", "x", other.public_key(), other, ca=True))
    with pytest.raises(AN.AppleJWSError, match="Root"):
        _verify(key, c)
