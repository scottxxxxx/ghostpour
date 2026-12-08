"""QA (qa-backend, round 5): the help_ask per-IP limit reads the FIRST X-Forwarded-For entry,
which the caller writes (a proxy appends; it does not replace). A caller
that rotates both device_id and a fake first XFF entry is never limited, so
an anonymous script spends the whole daily cap and turns Help off for
everyone until the UTC day ends."""
from tests.test_help_ask import _body, _post, _uuid, client, model  # noqa: F401


def test_spoofed_first_xff_entry_bypasses_the_ip_limit(client, model):  # noqa: F811
    real_proxy_peer = "10.0.0.1"
    codes = []
    for i in range(45):
        hdr = {"X-Forwarded-For": f"203.0.113.{i}, 198.51.100.7, {real_proxy_peer}"}
        codes.append(_post(client, _body(device_id=_uuid()), hdr).status_code)
    print("codes:", {c: codes.count(c) for c in set(codes)})
    assert codes.count(429) >= 45 - 30, "45 asks from one real client, never limited"
