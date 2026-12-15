"""Christoph 2026-12-15: "we cancel the quality signoff in general. they
should not block". With QUALITY_SIGNOFF_REQUIRED off (the prod default) a
customer change is approved with the customer's yes and the PM sign-off;
Quality is never owed, never asked and holds neither approval nor release.
Quality may still sign (four eyes kept)."""
import pytest

from app.services import cm_switches
from tests.test_ecr_solid_commercial import (  # noqa: F401  (fixtures)
    _YES, _answer, quoted,
)
from tests.test_offers import _auth, offer_world  # noqa: F401

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _quality_optional(monkeypatch, _quality_signoff_required):
    monkeypatch.setattr(cm_switches, "QUALITY_SIGNOFF_REQUIRED", False)


def test_the_prod_default_is_off():
    from pathlib import Path
    ns: dict = {"__name__": "fresh_switches"}
    exec(Path(cm_switches.__file__).read_text(), ns)
    assert ns["QUALITY_SIGNOFF_REQUIRED"] is False
    assert ns["signoff_sides"]() == ("pm",)


async def test_pm_sign_and_the_customers_yes_approve(client, quoted):
    cid = quoted["change_id"]
    sales, pm = await _auth(client, "sales"), await _auth(client, "pm")
    res = await _answer(client, cid, sales, _YES)
    assert res.status_code == 200, res.text
    # NEGATIVE: the yes alone does not approve
    assert res.json()["status"] == "quoted"
    res = await client.post(f"/api/v1/changes/{cid}/sign-off", json={"role": "pm"}, headers=pm)
    assert res.status_code == 200, res.text
    assert res.json()["status"] == "approved"
    assert res.json()["quality_signed_by"] is None


async def test_pm_first_then_the_yes_approves(client, quoted):
    cid = quoted["change_id"]
    sales, pm = await _auth(client, "sales"), await _auth(client, "pm")
    res = await client.post(f"/api/v1/changes/{cid}/sign-off", json={"role": "pm"}, headers=pm)
    assert res.status_code == 200, res.text
    res = await _answer(client, cid, sales, _YES)
    assert res.status_code == 200, res.text
    assert res.json()["status"] == "approved"


async def test_quality_is_never_asked_and_may_still_sign(client, quoted):
    cid = quoted["change_id"]
    sales = await _auth(client, "sales")
    from tests.conftest import ENGINEER_PASSWORD, login
    q = await login(client, "off-quality@test.io", ENGINEER_PASSWORD)
    res = await _answer(client, cid, sales, _YES)
    assert res.status_code == 200, res.text
    tasks = (await client.get("/api/v1/changes/my-tasks", headers=q)).json()
    rows = tasks if isinstance(tasks, list) else tasks.get("tasks", [])
    assert not [t for t in rows if t.get("change_id") == cid
                and "sign" in str(t.get("kind", ""))]
    detail = (await client.get(f"/api/v1/changes/{cid}", headers=sales)).json()
    keys = [i["key"] for i in (detail.get("next_step") or {}).get("items", [])]
    assert "quality_signoff" not in keys and "pm_signoff" in keys
    # optional signature: recorded, does not approve on its own
    res = await client.post(f"/api/v1/changes/{cid}/sign-off", json={"role": "quality"}, headers=q)
    assert res.status_code == 200, res.text
    assert res.json()["status"] == "quoted"
    assert res.json()["quality_signed_by"] is not None


async def test_switch_on_brings_the_quality_signature_back(client, quoted, monkeypatch):
    monkeypatch.setattr(cm_switches, "QUALITY_SIGNOFF_REQUIRED", True)
    cid = quoted["change_id"]
    sales, pm = await _auth(client, "sales"), await _auth(client, "pm")
    await _answer(client, cid, sales, _YES)
    res = await client.post(f"/api/v1/changes/{cid}/sign-off", json={"role": "pm"}, headers=pm)
    assert res.status_code == 200, res.text
    assert res.json()["status"] == "quoted"
