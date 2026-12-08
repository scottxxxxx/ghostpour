"""R4: an unauthenticated caller drains the offer-code pool by inventing
device_ids. /v1/promo/resolve needs no token and reserves one fresh code per
new device_id (offer_dispense.py: device_id fallback), with no rate limit."""
import uuid

from tests.test_offer_dispense import SS, _offer_campaign, _offer_cta, _seed_pool


def test_anonymous_device_ids_drain_the_pool(client, tmp_db_path):
    codes = [f"CODE{i:03d}" for i in range(30)]
    _seed_pool(tmp_db_path, codes)
    _offer_campaign(client, "harvest")
    got = set()
    statuses = []
    for _ in range(40):
        r = client.get(f"/v1/promo/resolve?device_id={uuid.uuid4()}", headers=SS)
        statuses.append(r.status_code)
        try:
            got.add(_offer_cta(r.json())["action"]["value"])
        except Exception:  # noqa: BLE001 (CTA suppressed once exhausted)
            pass
    print("statuses:", sorted(set(statuses)), "codes harvested:", len(got))
    assert len(got) < len(codes), f"harvested all {len(got)} one-time codes with no sign-in"
