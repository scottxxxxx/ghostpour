"""R6 on #1347: an app that leaves the shared meter must be capped by
SOMETHING, or the startup audit must name it. Pure functions, no network."""
import pytest

from app.services import app_budget, tr_budget


def _reg(shape):
    budget = {"enabled": True, "own_account_meter": True,
              "monthly_cost_limit_usd": {"free": 5.0, "paid": 25.0}}
    if shape is not None:
        budget["shape"] = shape
    return {"apps": {"demo2": {"dir": "demo2", "anonymous_accounts": True, "budget": budget}}}


@pytest.mark.parametrize("shape", ["entitlement", "flat", None, "Entitlement", "entitlment", "per_plan"])
def test_off_the_shared_meter_means_some_cap_runs_or_the_audit_says_so(shape, monkeypatch):
    reg = _reg(shape)
    if shape == "flat":
        reg["apps"]["demo2"]["budget"]["monthly_cost_limit_usd"] = 3.0
    monkeypatch.setattr("app.services.app_registry.anonymous_apps", lambda: frozenset({"demo2"}))
    off_meter = app_budget.meters_on_its_own(reg, "demo2")
    entitlement_gate = tr_budget.is_entitlement_app(reg, "demo2")
    flat_gate = app_budget.flat_cap_usd({}, reg, "demo2") is not None
    audited = any(v["app_id"] == "demo2"
                  for v in app_budget.audit_uncapped_reachable_apps({}, reg, ""))
    # Adapted by dev-platform with the fix: an unrecognised shape now stays ON
    # the shared meter (fail closed) and the startup shape audit names it, so
    # the property is "off the meter implies a gate", plus "always audited
    # when no gate runs".
    shape_audited = any(v["app_id"] == "demo2"
                        for v in app_budget.audit_budget_shapes({}, reg))
    if not (entitlement_gate or flat_gate):
        assert not off_meter and shape_audited, f"shape={shape!r}"
        return
    assert entitlement_gate or flat_gate or audited, \
        f"shape={shape!r}: off the shared meter, no gate runs, and the audit is silent"
