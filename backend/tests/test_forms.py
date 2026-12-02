"""SEP forms engine: definitions, instances, events, SEP item linking."""
import pytest_asyncio
from sqlalchemy import select

from app.models.forms import FormDefinition, FormInstance, FormEvent


@pytest_asyncio.fixture(autouse=True)
async def _engineer_is_project_manager(session_factory, seed):
    """PM/Quality signatures are department-gated (user_can_sign_off): the
    seeded engineer signs as PM, so make them a Project Manager member."""
    from tests.conftest import make_department_member
    await make_department_member(session_factory, seed["engineer_id"], "Project Manager")


async def test_models_roundtrip(session_factory, seed):
    async with session_factory() as s:
        d = FormDefinition(key="t", version=1, title="T", implements=None, cardinality="single",
                           gate_items=False, body={"sections": []})
        s.add(d)
        await s.flush()
        inst = FormInstance(project_id=seed["project_id"], definition_id=d.id, status="draft",
                            data={"a": 1}, created_by=seed["admin_id"], updated_by=seed["admin_id"])
        s.add(inst)
        await s.flush()
        s.add(FormEvent(instance_id=inst.id, user_id=seed["admin_id"], event="created"))
        await s.commit()
    async with session_factory() as s:
        got = (await s.execute(select(FormInstance))).scalar_one()
        assert got.data == {"a": 1}
        ev = (await s.execute(select(FormEvent))).scalar_one()
        assert ev.event == "created" and ev.role is None


import pytest
from datetime import datetime

from app.forms.loader import load_definitions
from app.forms.service import (
    create_instance, save_instance, submit_instance, reopen_instance, sign_instance,
    signatures_state, FormError,
)
from app.models import User
from app.models.sep import SepWorkItem, SepItemAudit, SepGate


async def _user(session_factory, uid):
    async with session_factory() as s:
        return await s.get(User, uid)


async def _activate_sep(client, auth, project_id):
    res = await client.post(f"/api/v1/sep/projects/{project_id}/activate", headers=auth)
    assert res.status_code == 201, res.text


async def test_create_prefills_and_enforces_single(session_factory, seed, client, eng_auth):
    await _activate_sep(client, eng_auth, seed["project_id"])
    async with session_factory() as s:
        await load_definitions(s)
        await s.commit()
    user = await _user(session_factory, seed["engineer_id"])
    async with session_factory() as s:
        inst = await create_instance(s, seed["project_id"], "risk_assessment", user)
        await s.commit()
        assert inst.status == "draft"
        assert inst.data["header"]["project_no"] == "proj"
        assert inst.data["header"]["project_manager"] == seed["engineer_id"]
        assert len(inst.data["header"]["date"]) == 10
        with pytest.raises(FormError) as ei:
            await create_instance(s, seed["project_id"], "risk_assessment", user)
        assert ei.value.status == 409
        with pytest.raises(FormError) as ei:
            await create_instance(s, seed["project_id"], "nope", user)
        assert ei.value.status == 404
        # multi cardinality allows a second instance
        await create_instance(s, seed["project_id"], "deviation_agreement", user)
        await create_instance(s, seed["project_id"], "deviation_agreement", user)
        await s.commit()


async def test_contact_list_prefills_team_from_sep_responsibles(session_factory, seed, client, eng_auth):
    await _activate_sep(client, eng_auth, seed["project_id"])
    async with session_factory() as s:
        await load_definitions(s)
        item = (await s.execute(select(SepWorkItem).where(SepWorkItem.project_id == seed["project_id"]).limit(1))).scalar_one()
        item.responsible_id = seed["admin_id"]
        await s.commit()
    user = await _user(session_factory, seed["engineer_id"])
    async with session_factory() as s:
        inst = await create_instance(s, seed["project_id"], "contact_list", user)
        assert [r["name"] for r in inst.data["contacts"]] == ["Admin"]
        assert inst.data["contacts"][0]["email"] == "admin@test.io"


async def test_save_recomputes_and_records_diff(session_factory, seed, client, eng_auth):
    await _activate_sep(client, eng_auth, seed["project_id"])
    async with session_factory() as s:
        await load_definitions(s); await s.commit()
    user = await _user(session_factory, seed["engineer_id"])
    async with session_factory() as s:
        inst = await create_instance(s, seed["project_id"], "risk_assessment", user)
        data = dict(inst.data)
        data["risks"] = [{"gate": "K0/RG1", "risk": "Late tooling", "q": 0.5, "c": 0.5, "s": 1, "p": 1, "status": "open"}]
        inst = await save_instance(s, inst, data, user)
        await s.commit()
        assert inst.data["risks"][0]["rkz"] == pytest.approx(2.0)
        assert inst.data["risks"][0]["priority"] == "very_high"
        assert inst.data["risks_footer"]["Open"] == 1
        ev = [e for e in inst.events if e.event == "saved"][-1]
        assert "risks" in ev.diff


async def test_submit_flips_linked_items_and_reopen_restores(session_factory, seed, client, eng_auth):
    await _activate_sep(client, eng_auth, seed["project_id"])
    async with session_factory() as s:
        await load_definitions(s); await s.commit()
    user = await _user(session_factory, seed["engineer_id"])
    async with session_factory() as s:
        inst = await create_instance(s, seed["project_id"], "project_legitimization", user)
        with pytest.raises(FormError) as ei:
            await submit_instance(s, inst, user)
        assert ei.value.status == 422 and "budget" in ei.value.extra["missing"]
        data = dict(inst.data)
        data["header"]["project_title"] = "P"
        data["budget"] = [{"item": "Tooling", "budget": 1000}]
        inst = await save_instance(s, inst, data, user)
        # one linked item is not_applicable: must stay untouched
        na_item = (await s.execute(select(SepWorkItem).join(SepGate).where(
            SepWorkItem.project_id == seed["project_id"], SepGate.code == "K/RG2", SepWorkItem.item_no == 7))).scalar_one()
        na_item.status = "not_applicable"
        await s.flush()
        inst = await submit_instance(s, inst, user)
        await s.commit()
        assert inst.status == "submitted" and inst.submitted_by == user.id
        k0 = (await s.execute(select(SepWorkItem).join(SepGate).where(
            SepWorkItem.project_id == seed["project_id"], SepGate.code == "K0/RG1", SepWorkItem.item_no == 39))).scalar_one()
        assert k0.status == "done" and k0.remark == "via form Project Legitimization"
        await s.refresh(na_item)
        assert na_item.status == "not_applicable"
        audits = (await s.execute(select(SepItemAudit).where(SepItemAudit.item_id == k0.id))).scalars().all()
        assert audits[-1].new_value == "done" and audits[-1].user_id == user.id
        # saving a submitted form is refused
        with pytest.raises(FormError) as ei:
            await save_instance(s, inst, data, user)
        assert ei.value.status == 409
        inst = await reopen_instance(s, inst, user)
        await s.commit()
        await s.refresh(k0)
        assert inst.status == "reopened" and k0.status == "open"


async def test_submit_does_not_touch_closed_gate_items(session_factory, seed, client, eng_auth):
    await _activate_sep(client, eng_auth, seed["project_id"])
    async with session_factory() as s:
        await load_definitions(s)
        gate = (await s.execute(select(SepGate).where(SepGate.project_id == seed["project_id"], SepGate.code == "K0/RG1"))).scalar_one()
        gate.status = "closed"
        await s.commit()
    user = await _user(session_factory, seed["engineer_id"])
    async with session_factory() as s:
        inst = await create_instance(s, seed["project_id"], "risk_assessment", user)
        inst = await submit_instance(s, inst, user)
        await s.commit()
        k0 = (await s.execute(select(SepWorkItem).join(SepGate).where(
            SepWorkItem.project_id == seed["project_id"], SepGate.code == "K0/RG1", SepWorkItem.item_no == 2))).scalar_one()
        assert k0.status == "open"


async def test_signatures_four_eyes(session_factory, seed, client, eng_auth):
    await _activate_sep(client, eng_auth, seed["project_id"])
    async with session_factory() as s:
        await load_definitions(s); await s.commit()
    eng = await _user(session_factory, seed["engineer_id"])
    adm = await _user(session_factory, seed["admin_id"])
    async with session_factory() as s:
        inst = await create_instance(s, seed["project_id"], "project_legitimization", eng)
        data = dict(inst.data); data["header"]["project_title"] = "P"; data["budget"] = [{"item": "Tooling", "budget": 1}]
        inst = await save_instance(s, inst, data, eng)
        inst = await submit_instance(s, inst, eng)
        with pytest.raises(FormError):
            await sign_instance(s, inst, "quality", eng)  # role not in definition
        inst = await sign_instance(s, inst, "pm", eng)
        with pytest.raises(FormError):
            await sign_instance(s, inst, "md", eng)  # same user, second role
        with pytest.raises(FormError):
            await sign_instance(s, inst, "pm", adm)  # already signed
        inst = await sign_instance(s, inst, "md", adm)
        await s.commit()
        state = signatures_state(inst)
        assert state["pm"]["user_id"] == eng.id and state["md"]["user_id"] == adm.id
        # reopen invalidates signatures
        inst = await reopen_instance(s, inst, eng)
        assert signatures_state(inst) == {"md": None, "pm": None}


async def _seed_defs(session_factory):
    async with session_factory() as s:
        await load_definitions(s); await s.commit()


async def test_api_lifecycle(client, eng_auth, admin_auth, seed, session_factory):
    await _activate_sep(client, eng_auth, seed["project_id"])
    await _seed_defs(session_factory)
    res = await client.get("/api/v1/forms/definitions", headers=eng_auth)
    assert res.status_code == 200 and {d["key"] for d in res.json()} >= {"risk_assessment", "lop"}

    res = await client.post(f"/api/v1/forms/projects/{seed['project_id']}/instances", json={"key": "project_legitimization"}, headers=eng_auth)
    assert res.status_code == 201, res.text
    inst = res.json()
    assert inst["status"] == "draft" and inst["data"]["header"]["project_no"] == "proj"
    res = await client.post(f"/api/v1/forms/projects/{seed['project_id']}/instances", json={"key": "project_legitimization"}, headers=eng_auth)
    assert res.status_code == 409

    res = await client.get(f"/api/v1/forms/instances/{inst['id']}", headers=eng_auth)
    assert res.status_code == 200 and res.json()["definition"]["key"] == "project_legitimization"
    assert [e["event"] for e in res.json()["events"]] == ["created"]

    res = await client.post(f"/api/v1/forms/instances/{inst['id']}/submit", headers=eng_auth)
    assert res.status_code == 422 and "budget" in res.json()["detail"]["missing"]

    data = inst["data"]; data["header"]["project_title"] = "P"; data["budget"] = [{"item": "Tooling", "budget": 5}]
    res = await client.patch(f"/api/v1/forms/instances/{inst['id']}", json={"data": data}, headers=eng_auth)
    assert res.status_code == 200 and res.json()["data"]["budget_footer"]["Total budget"] == 5

    res = await client.post(f"/api/v1/forms/instances/{inst['id']}/submit", headers=eng_auth)
    assert res.status_code == 200 and res.json()["status"] == "submitted"
    assert res.json()["signatures"] == {"md": None, "pm": None}

    res = await client.post(f"/api/v1/forms/instances/{inst['id']}/sign", json={"role": "pm"}, headers=eng_auth)
    assert res.status_code == 200 and res.json()["signatures"]["pm"]["user_name"] == "Engineer"
    res = await client.post(f"/api/v1/forms/instances/{inst['id']}/sign", json={"role": "md"}, headers=eng_auth)
    assert res.status_code == 409
    res = await client.post(f"/api/v1/forms/instances/{inst['id']}/sign", json={"role": "md"}, headers=admin_auth)
    assert res.status_code == 200

    # SEP payload shows the form on its items
    sep = (await client.get(f"/api/v1/sep/projects/{seed['project_id']}", headers=eng_auth)).json()
    k0 = next(g for g in sep["gates"] if g["code"] == "K0/RG1")
    item39 = next(i for i in k0["items"] if i["item_no"] == 39)
    assert item39["form"] == {"key": "project_legitimization", "title": "Project Legitimization",
                              "instance_id": inst["id"], "status": "submitted"}
    assert item39["status"] == "done"
    item2 = next(i for i in k0["items"] if i["item_no"] == 2)
    assert item2["form"]["key"] == "risk_assessment" and item2["form"]["instance_id"] is None

    res = await client.post(f"/api/v1/forms/instances/{inst['id']}/reopen", headers=admin_auth)
    assert res.status_code == 200 and res.json()["status"] == "reopened"

    res = await client.get(f"/api/v1/forms/projects/{seed['project_id']}", headers=eng_auth)
    assert res.status_code == 200
    groups = {g["key"]: g for g in res.json()}
    assert groups["project_legitimization"]["instances"][0]["status"] == "reopened"
    assert groups["lop"]["instances"] == [] and groups["lop"]["cardinality"] == "single"


async def test_my_forms(client, eng_auth, admin_auth, seed, session_factory):
    await _activate_sep(client, eng_auth, seed["project_id"])
    await _seed_defs(session_factory)
    res = await client.post(f"/api/v1/forms/projects/{seed['project_id']}/instances", json={"key": "lop"}, headers=eng_auth)
    assert res.status_code == 201
    mine = (await client.get("/api/v1/forms/my-forms", headers=eng_auth)).json()
    assert [m["key"] for m in mine] == ["lop"] and mine[0]["reason"] == "draft"
    assert (await client.get("/api/v1/forms/my-forms", headers=admin_auth)).json() == []


async def test_sep_references_on_items(client, eng_auth, seed):
    await _activate_sep(client, eng_auth, seed["project_id"])
    sep = (await client.get(f"/api/v1/sep/projects/{seed['project_id']}", headers=eng_auth)).json()
    k2 = next(g for g in sep["gates"] if g["code"] == "K/RG2")
    item10 = next(i for i in k2["items"] if i["item_no"] == 10)
    assert any(r["title"].startswith("Process description") for r in item10["references"])


from app.forms.risks import risk_rows_by_gate, copy_sep_risks_to_forms
from app.models.sep import SepRisk


async def test_gate_color_and_signoff_use_form_risks(client, eng_auth, admin_auth, seed, session_factory):
    await _activate_sep(client, eng_auth, seed["project_id"])
    await _seed_defs(session_factory)
    res = await client.post(f"/api/v1/forms/projects/{seed['project_id']}/instances", json={"key": "risk_assessment"}, headers=eng_auth)
    inst = res.json()
    data = inst["data"]
    data["risks"] = [{"gate": "K0/RG1", "risk": "x", "q": 1, "c": 1, "s": 1, "p": 1, "status": "open"}]
    await client.patch(f"/api/v1/forms/instances/{inst['id']}", json={"data": data}, headers=eng_auth)
    sep = (await client.get(f"/api/v1/sep/projects/{seed['project_id']}", headers=eng_auth)).json()
    k0 = sep["gates"][0]
    assert k0["color"] == "red" and k0["open_risks"] == 1
    # sign-off blocked: incomplete action plan
    res = await client.post(f"/api/v1/sep/gates/{k0['id']}/sign-off", json={"role": "pm"}, headers=eng_auth)
    assert res.status_code == 409 and "countermeasure" in res.text
    # complete the plan within 14 days, then PM sign-off passes
    from datetime import date, timedelta
    data["risks"][0].update({"countermeasure": "fix", "responsible": seed["admin_id"],
                             "due": (date.today() + timedelta(days=3)).isoformat()})
    await client.patch(f"/api/v1/forms/instances/{inst['id']}", json={"data": data}, headers=eng_auth)
    res = await client.post(f"/api/v1/sep/gates/{k0['id']}/sign-off", json={"role": "pm"}, headers=eng_auth)
    assert res.status_code == 200, res.text



async def test_ungated_risk_row_blocks_every_sign_off(client, eng_auth, seed, session_factory):
    """A row whose gate was never picked colours no gate; it must still block sign-off."""
    await _activate_sep(client, eng_auth, seed["project_id"])
    await _seed_defs(session_factory)
    from datetime import date, timedelta
    due = (date.today() + timedelta(days=3)).isoformat()
    res = await client.post(f"/api/v1/forms/projects/{seed['project_id']}/instances",
                            json={"key": "risk_assessment"}, headers=eng_auth)
    inst = res.json()
    data = inst["data"]
    data["risks"] = [{"gate": "", "risk": "no gate picked", "q": 1, "c": 1, "s": 1, "p": 1,
                      "status": "open", "countermeasure": "fix", "responsible": seed["admin_id"], "due": due}]
    await client.patch(f"/api/v1/forms/instances/{inst['id']}", json={"data": data}, headers=eng_auth)

    sep = (await client.get(f"/api/v1/sep/projects/{seed['project_id']}", headers=eng_auth)).json()
    k0 = sep["gates"][0]
    # the row belongs to no gate, so it colours none of them
    assert all(g["open_risks"] == 0 for g in sep["gates"])
    res = await client.post(f"/api/v1/sep/gates/{k0['id']}/sign-off", json={"role": "pm"}, headers=eng_auth)
    assert res.status_code == 409 and "no gate" in res.json()["detail"]

    # assigning the gate clears the blind spot; the plan is already complete
    data["risks"][0]["gate"] = "K0/RG1"
    await client.patch(f"/api/v1/forms/instances/{inst['id']}", json={"data": data}, headers=eng_auth)
    res = await client.post(f"/api/v1/sep/gates/{k0['id']}/sign-off", json={"role": "pm"}, headers=eng_auth)
    assert res.status_code == 200, res.text


async def test_copy_sep_risks_to_forms(session_factory, seed, client, eng_auth):
    await _activate_sep(client, eng_auth, seed["project_id"])
    await _seed_defs(session_factory)
    async with session_factory() as s:
        gate = (await s.execute(select(SepGate).where(SepGate.project_id == seed["project_id"], SepGate.seq == 1))).scalar_one()
        s.add(SepRisk(gate_id=gate.id, project_id=seed["project_id"], effect="Old risk", q_impact=0.5, c_impact=0.5,
                      s_impact=0, probability=1, countermeasure="do it", responsible_id=seed["admin_id"],
                      status="started", created_by=seed["admin_id"]))
        await s.commit()
    async with session_factory() as s:
        n = await copy_sep_risks_to_forms(s)
        await s.commit()
        assert n == 1
        rows = await risk_rows_by_gate(s, seed["project_id"])
        r = rows["K0/RG1"][0]
        assert r["risk"] == "Old risk" and r["rkz"] == pytest.approx(1.0) and r["priority"] == "high"
        assert r["status"] == "started" and r["responsible"] == seed["admin_id"]
        # idempotent
        assert await copy_sep_risks_to_forms(s) == 0


async def test_pdf_export(client, eng_auth, seed, session_factory):
    await _activate_sep(client, eng_auth, seed["project_id"])
    await _seed_defs(session_factory)
    inst = (await client.post(f"/api/v1/forms/projects/{seed['project_id']}/instances", json={"key": "lop"}, headers=eng_auth)).json()
    res = await client.get(f"/api/v1/forms/instances/{inst['id']}/export.pdf", headers=eng_auth)
    assert res.status_code == 200 and res.headers["content-type"].startswith("application/pdf")
    assert res.content[:4] == b"%PDF"


async def test_pdf_export_escapes_special_chars_list_and_computed_column(client, eng_auth, seed, session_factory):
    """Text with '<', '&', '>' must not break reportlab's Paragraph parser, a list-shaped
    (multichoice-style) value must render as a joined string, and a computed table column
    (rkz, filled by recompute() on save) must be present in the export."""
    await _activate_sep(client, eng_auth, seed["project_id"])
    await _seed_defs(session_factory)
    inst = (await client.post(f"/api/v1/forms/projects/{seed['project_id']}/instances",
                              json={"key": "risk_assessment"}, headers=eng_auth)).json()
    data = inst["data"]
    data["header"]["project_title"] = "A & B <script>alert(1)</script>"
    data["header"]["classification"] = ["Confidential", "Internal"]
    data["risks"] = [{"gate": "K0/RG1", "risk": "R < 1 & C > 2", "impact": "high", "q": 0.5, "c": 0.5, "s": 0.5,
                      "p": 1, "countermeasure": "mitigate", "responsible": seed["engineer_id"], "status": "open"}]
    res = await client.patch(f"/api/v1/forms/instances/{inst['id']}", json={"data": data}, headers=eng_auth)
    assert res.status_code == 200
    assert res.json()["data"]["risks"][0]["rkz"] == pytest.approx(1.5)  # computed column landed in the saved row
    res = await client.get(f"/api/v1/forms/instances/{inst['id']}/export.pdf", headers=eng_auth)
    assert res.status_code == 200 and res.headers["content-type"].startswith("application/pdf")
    assert res.content[:4] == b"%PDF"


async def test_pdf_export_submitted_with_signatures_and_history(client, eng_auth, admin_auth, seed, session_factory):
    """A submitted, partially signed instance must render both the signatures block and the
    event-history table."""
    await _activate_sep(client, eng_auth, seed["project_id"])
    await _seed_defs(session_factory)
    inst = (await client.post(f"/api/v1/forms/projects/{seed['project_id']}/instances",
                              json={"key": "project_legitimization"}, headers=eng_auth)).json()
    data = inst["data"]; data["header"]["project_title"] = "P"; data["budget"] = [{"item": "Tooling", "budget": 5}]
    res = await client.patch(f"/api/v1/forms/instances/{inst['id']}", json={"data": data}, headers=eng_auth)
    assert res.status_code == 200
    res = await client.post(f"/api/v1/forms/instances/{inst['id']}/submit", headers=eng_auth)
    assert res.status_code == 200
    res = await client.post(f"/api/v1/forms/instances/{inst['id']}/sign", json={"role": "pm"}, headers=eng_auth)
    assert res.status_code == 200
    res = await client.get(f"/api/v1/forms/instances/{inst['id']}/export.pdf", headers=eng_auth)
    assert res.status_code == 200 and res.headers["content-type"].startswith("application/pdf")
    assert res.content[:4] == b"%PDF"


async def test_reopen_reverts_items_it_flipped_and_leaves_remarks_alone(session_factory, seed, client, eng_auth):
    """Reopen keys off the ids recorded in the submitted event, not off the display remark:
    an item that already carried a remark is still flipped on submit and reverted on reopen,
    and its remark is never rewritten. An item ticked done by hand in between stays done."""
    await _activate_sep(client, eng_auth, seed["project_id"])
    async with session_factory() as s:
        await load_definitions(s)
        item = (await s.execute(select(SepWorkItem).join(SepGate).where(
            SepWorkItem.project_id == seed["project_id"], SepGate.code == "K0/RG1",
            SepWorkItem.item_no == 2))).scalar_one()
        item.remark = "handled by Bob"
        await s.commit()
    user = await _user(session_factory, seed["engineer_id"])
    async with session_factory() as s:
        inst = await create_instance(s, seed["project_id"], "risk_assessment", user)
        inst = await submit_instance(s, inst, user)
        await s.commit()
        k0 = (await s.execute(select(SepWorkItem).join(SepGate).where(
            SepWorkItem.project_id == seed["project_id"], SepGate.code == "K0/RG1",
            SepWorkItem.item_no == 2))).scalar_one()
        assert k0.status == "done" and k0.remark == "handled by Bob"
        ev = [e for e in inst.events if e.event == "submitted"][-1]
        assert ev.diff == {"items": [k0.id]}

        inst = await reopen_instance(s, inst, user)
        await s.commit()
        await s.refresh(k0)
        assert k0.status == "open" and k0.remark == "handled by Bob" and k0.completed_at is None
        audits = (await s.execute(select(SepItemAudit).where(SepItemAudit.item_id == k0.id))).scalars().all()
        assert [(a.old_value, a.new_value) for a in audits] == [("open", "done"), ("done", "open")]


async def test_reopen_leaves_items_this_submission_did_not_flip(session_factory, seed, client, eng_auth):
    """An item already done before the submission is not in the event's item list, so reopen
    must leave it done."""
    await _activate_sep(client, eng_auth, seed["project_id"])
    async with session_factory() as s:
        await load_definitions(s)
        item = (await s.execute(select(SepWorkItem).join(SepGate).where(
            SepWorkItem.project_id == seed["project_id"], SepGate.code == "K0/RG1",
            SepWorkItem.item_no == 2))).scalar_one()
        item.status = "done"
        item.completed_at = datetime.utcnow()
        await s.commit()
    user = await _user(session_factory, seed["engineer_id"])
    async with session_factory() as s:
        inst = await create_instance(s, seed["project_id"], "risk_assessment", user)
        inst = await submit_instance(s, inst, user)
        assert [e for e in inst.events if e.event == "submitted"][-1].diff == {"items": []}
        inst = await reopen_instance(s, inst, user)
        await s.commit()
        k0 = (await s.execute(select(SepWorkItem).join(SepGate).where(
            SepWorkItem.project_id == seed["project_id"], SepGate.code == "K0/RG1",
            SepWorkItem.item_no == 2))).scalar_one()
        assert k0.status == "done"
        assert (await s.execute(select(SepItemAudit).where(SepItemAudit.item_id == k0.id))).scalars().all() == []


async def test_save_rejects_malformed_data(session_factory, seed, client, eng_auth):
    await _activate_sep(client, eng_auth, seed["project_id"])
    async with session_factory() as s:
        await load_definitions(s); await s.commit()
    user = await _user(session_factory, seed["engineer_id"])
    async with session_factory() as s:
        inst = await create_instance(s, seed["project_id"], "risk_assessment", user)
        await s.commit()
        base = dict(inst.data)

        for bad in ({**base, "risks": "oops"}, {**base, "risks": [1]},
                    {**base, "risks": [{"gate": "K0/RG1", "q": "0.5"}]},
                    {**base, "risks": [{"gate": "K0/RG1", "q": True}]},
                    {**base, "header": "oops"}):
            with pytest.raises(FormError) as ei:
                await save_instance(s, inst, bad, user)
            assert ei.value.status == 422 and ei.value.extra["problems"]

        # the valid shipped data still saves
        good = {**base, "risks": [{"gate": "K0/RG1", "risk": "r", "q": 0.5, "c": 0.5, "s": 1, "p": 1,
                                   "status": "open", "responsible": seed["engineer_id"]}]}
        inst = await save_instance(s, inst, good, user)
        await s.commit()
        assert inst.data["risks"][0]["rkz"] == pytest.approx(2.0)


async def test_all_shipped_definitions_accept_their_prefilled_data(session_factory, seed, client, eng_auth):
    """validate_data must not reject what create_instance itself produced."""
    from app.forms.validate import validate_data
    await _activate_sep(client, eng_auth, seed["project_id"])
    async with session_factory() as s:
        await load_definitions(s); await s.commit()
    user = await _user(session_factory, seed["engineer_id"])
    async with session_factory() as s:
        for key in ("risk_assessment", "project_legitimization", "contact_list", "lop",
                    "deviation_agreement", "sales_pm_handover", "feasibility_agreement"):
            inst = await create_instance(s, seed["project_id"], key, user)
            assert validate_data(inst.definition.body, inst.data) == [], key
        await s.commit()


async def test_api_rejects_malformed_and_oversized_payloads(client, eng_auth, seed, session_factory):
    await _activate_sep(client, eng_auth, seed["project_id"])
    await _seed_defs(session_factory)
    inst = (await client.post(f"/api/v1/forms/projects/{seed['project_id']}/instances",
                              json={"key": "risk_assessment"}, headers=eng_auth)).json()
    data = dict(inst["data"])

    res = await client.patch(f"/api/v1/forms/instances/{inst['id']}",
                             json={"data": {**data, "risks": "oops"}}, headers=eng_auth)
    assert res.status_code == 422 and res.json()["detail"]["problems"]

    res = await client.patch(f"/api/v1/forms/instances/{inst['id']}",
                             json={"data": {**data, "risks": [{"gate": "K0/RG1", "q": "0.5"}]}}, headers=eng_auth)
    assert res.status_code == 422 and res.json()["detail"]["problems"]

    huge = {**data, "risks": [{"gate": "K0/RG1", "risk": "x" * 2000} for _ in range(700)]}
    res = await client.patch(f"/api/v1/forms/instances/{inst['id']}", json={"data": huge}, headers=eng_auth)
    assert res.status_code == 413


def test_recompute_degrades_bad_cells_to_none():
    """A wrong-typed cell or a misused function must yield None, never an exception."""
    from app.forms.compute import recompute
    body = {"sections": [
        {"id": "t", "kind": "table", "columns": [
            {"id": "q", "type": "number"},
            {"id": "rkz", "type": "computed", "expr": "q + 1"},
            {"id": "oops", "type": "computed", "expr": "band(q)"},
        ]},
        {"id": "f", "kind": "fields", "fields": [
            {"id": "a", "type": "number"},
            {"id": "b", "type": "computed", "expr": "band(a)"},
        ]},
    ]}
    out = recompute(body, {"t": [{"q": "abc"}], "f": {"a": 1}})
    assert out["t"][0]["rkz"] is None and out["t"][0]["oops"] is None
    assert out["f"]["b"] is None


# ---- section owners (owner_departments) and the either-or signature ----------
# feasibility_agreement is the first form that uses both.

from app.forms.rights import locked_sections

FEASIBILITY = "feasibility_agreement"
SALES_SECTIONS = {"header", "checklist_sales", "risks_pm_sales", "conclusion"}
QUALITY_SECTIONS = {"checklist_quality", "risks_quality"}
ALL_SECTIONS = SALES_SECTIONS | QUALITY_SECTIONS | {
    "checklist_pm", "checklist_purchasing", "checklist_logistics",
    "risks_purchasing_logistics", "risks_engineering", "risks_operations"}
SUBMIT_REFUSAL = "Only Project Manager or Sales on the project team, or an admin, can {} this form"
SIGN_REFUSAL = "Only {} on the project team, or an admin, may sign as {}"


async def _member(session_factory, client, admin_auth, seed, name, department, slot=None):
    """A new engineer in `department`; on the seeded project's team in `slot`
    ("responsible" or "backup") when given. Returns (user id, auth header)."""
    from tests.conftest import _lop_user, login, make_department_member
    uid = await _lop_user(session_factory, seed["org_id"], name)
    dept = await make_department_member(session_factory, uid, department)
    if slot:
        r = await client.put(f"/api/v1/projects/{seed['project_id']}/team", headers=admin_auth,
                             json={"department_id": dept, "user_id": uid, "slot": slot})
        assert r.status_code == 200, r.text
    return uid, await login(client, f"{name}@test.io")


@pytest_asyncio.fixture
async def feasibility(session_factory, seed, client, eng_auth, admin_auth):
    """The feasibility form on the seeded project, created by the seeded engineer
    (a Project Manager member who is NOT on the project team). Team: `karl` is
    the Sales responsible, `udo` the Quality backup; `quinn` sits in Quality
    but is not on the team."""
    from types import SimpleNamespace
    await _activate_sep(client, eng_auth, seed["project_id"])
    await _seed_defs(session_factory)
    karl, karl_auth = await _member(session_factory, client, admin_auth, seed, "karl", "Sales", "responsible")
    udo, udo_auth = await _member(session_factory, client, admin_auth, seed, "udo", "Quality", "backup")
    quinn, quinn_auth = await _member(session_factory, client, admin_auth, seed, "quinn", "Quality")
    res = await client.post(f"/api/v1/forms/projects/{seed['project_id']}/instances", json={"key": FEASIBILITY}, headers=eng_auth)
    assert res.status_code == 201, res.text
    return SimpleNamespace(id=res.json()["id"], data=res.json()["data"], karl=karl, karl_auth=karl_auth,
                           udo=udo, udo_auth=udo_auth, quinn=quinn, quinn_auth=quinn_auth)


async def _save_as(session_factory, instance_id, user_id, change):
    """Load the instance, apply change(data) to a copy of its data and save it as the user."""
    import copy
    from app.forms.service import load_instance
    async with session_factory() as s:
        inst = await load_instance(s, instance_id)
        data = copy.deepcopy(inst.data)
        change(data)
        inst = await save_instance(s, inst, data, await s.get(User, user_id))
        await s.commit()
        return inst.data


async def test_locked_sections_follow_the_project_team(session_factory, seed, feasibility):
    from app.forms.service import load_instance
    async with session_factory() as s:
        inst = await load_instance(s, feasibility.id)
        body, pid = inst.definition.body, inst.project_id

        async def locked(uid):
            return set(await locked_sections(s, body, pid, await s.get(User, uid)))

        # responsible and backup own their department's sections, and only those
        assert await locked(feasibility.karl) == ALL_SECTIONS - SALES_SECTIONS
        assert await locked(feasibility.udo) == ALL_SECTIONS - QUALITY_SECTIONS
        # membership of the department is not enough: the user must be named on the project team
        assert await locked(feasibility.quinn) == ALL_SECTIONS
        assert await locked(seed["engineer_id"]) == ALL_SECTIONS
        # an admin may change everything; an admin acting as a department is not an admin
        assert await locked(seed["admin_id"]) == set()
        admin = await s.get(User, seed["admin_id"])
        admin.acts_as_department_id = 1
        assert set(await locked_sections(s, body, pid, admin)) == ALL_SECTIONS
        del admin.acts_as_department_id


async def test_locked_sections_ignore_the_team_of_another_project(session_factory, seed, client, admin_auth, feasibility):
    """Being the Quality responsible of another project gives nothing on this one."""
    from app.forms.service import load_instance
    from app.models import Plant, Project
    from app.models.workflow import Department
    async with session_factory() as s:
        other = Project(plant_id=(await s.execute(select(Plant.id))).scalars().first(),
                        name="Other", code="other", status="active")
        s.add(other)
        await s.commit()
        quality = (await s.execute(select(Department.id).where(Department.name == "Quality"))).scalar_one()
    r = await client.put(f"/api/v1/projects/{other.id}/team", headers=admin_auth,
                         json={"department_id": quality, "user_id": feasibility.quinn})
    assert r.status_code == 200, r.text
    async with session_factory() as s:
        inst = await load_instance(s, feasibility.id)
        quinn = await s.get(User, feasibility.quinn)
        assert set(await locked_sections(s, inst.definition.body, inst.project_id, quinn)) == ALL_SECTIONS
        assert set(await locked_sections(s, inst.definition.body, other.id, quinn)) == ALL_SECTIONS - QUALITY_SECTIONS


async def test_locked_sections_ignore_a_stale_team_row(session_factory, seed, feasibility):
    """A responsible who left the department owns nothing (the row is stale)."""
    from sqlalchemy import delete
    from app.forms.service import load_instance
    from app.models.workflow import UserDepartment
    async with session_factory() as s:
        await s.execute(delete(UserDepartment).where(UserDepartment.user_id == feasibility.karl))
        await s.commit()
        inst = await load_instance(s, feasibility.id)
        assert set(await locked_sections(s, inst.definition.body, inst.project_id,
                                         await s.get(User, feasibility.karl))) == ALL_SECTIONS


async def test_save_allows_own_sections_and_refuses_the_others(session_factory, seed, feasibility):
    def sales_part(d):
        d["header"]["customer"] = "Brose"
        d["checklist_sales"]["q21"] = "Yes"
        d["risks_pm_sales"] = [{"risk": "New customer plant", "probability": "Low", "impact": "Medium"}]
        d["conclusion"]["result"] = "Feasible. Changes recommended."

    data = await _save_as(session_factory, feasibility.id, feasibility.karl, sales_part)
    assert data["header"]["customer"] == "Brose" and data["checklist_sales"]["q21"] == "Yes"
    assert data["risks_pm_sales"][0]["risk"] == "New customer plant"

    # the Quality backup fills the Quality part, a fields section and a risks table
    def quality_part(d):
        d["checklist_quality"]["q12"] = "Yes"
        d["risks_quality"] = [{"risk": "Cpk on the clip towers", "probability": "Medium", "impact": "High"}]

    data = await _save_as(session_factory, feasibility.id, feasibility.udo, quality_part)
    assert data["checklist_quality"]["q12"] == "Yes" and len(data["risks_quality"]) == 1
    assert data["header"]["customer"] == "Brose"   # the Sales part stayed

    # Sales may not answer for Quality, in a fields section or in a table
    for change, section in ((lambda d: d["checklist_quality"].update(q12="No"), "checklist_quality"),
                            (lambda d: d["risks_quality"].append({"risk": "x"}), "risks_quality"),
                            (lambda d: d["risks_quality"].clear(), "risks_quality"),
                            (lambda d: d["risks_engineering"].append({"risk": "x"}), "risks_engineering")):
        with pytest.raises(FormError) as ei:
            await _save_as(session_factory, feasibility.id, feasibility.karl, change)
        assert ei.value.status == 403 and ei.value.extra["sections"] == [section]
    assert "Evaluation checklist: Quality (owner: Quality)" in (await _refusal_of(
        session_factory, feasibility, feasibility.karl, lambda d: d["checklist_quality"].update(q12="No")))

    # Quality may not touch the header or the conclusion; a Quality member who is not on the team nothing
    with pytest.raises(FormError) as ei:
        await _save_as(session_factory, feasibility.id, feasibility.udo, lambda d: d["header"].update(customer="x"))
    assert ei.value.status == 403 and ei.value.extra["sections"] == ["header"]
    for uid in (feasibility.quinn, seed["engineer_id"]):
        with pytest.raises(FormError) as ei:
            await _save_as(session_factory, feasibility.id, uid, lambda d: d["checklist_quality"].update(q13="Yes"))
        assert ei.value.status == 403

    # nothing of the refused saves landed; an admin may change any section
    data = await _save_as(session_factory, feasibility.id, seed["admin_id"],
                          lambda d: d["risks_engineering"].append({"risk": "New toolmaker", "probability": "Low"}))
    assert data["checklist_quality"] == {"q12": "Yes"} and len(data["risks_quality"]) == 1
    assert data["header"]["customer"] == "Brose" and data["risks_engineering"][0]["risk"] == "New toolmaker"


async def _refusal_of(session_factory, feasibility, user_id, change) -> str:
    with pytest.raises(FormError) as ei:
        await _save_as(session_factory, feasibility.id, user_id, change)
    return ei.value.detail


async def test_save_keeps_locked_sections_the_client_left_out(session_factory, seed, feasibility):
    """The renderer sends only the reader's own sections. What the other owners
    saved in the meantime stays, where a whole-form save from an old copy would
    have put the old values back."""
    from app.forms.service import load_instance
    await _save_as(session_factory, feasibility.id, feasibility.udo,
                   lambda d: (d["checklist_quality"].update(q12="Yes"), d["risks_quality"].append({"risk": "r"})))
    async with session_factory() as s:
        inst = await load_instance(s, feasibility.id)
        karl = await s.get(User, feasibility.karl)
        own = {sid: inst.data[sid] for sid in SALES_SECTIONS}
        own["checklist_sales"] = {"q21": "No", "comments": "new customer"}
        inst = await save_instance(s, inst, own, karl)
        await s.commit()
        assert inst.data["checklist_sales"]["q21"] == "No"
        assert inst.data["checklist_quality"] == {"q12": "Yes"} and inst.data["risks_quality"] == [{"risk": "r"}]
        assert set(inst.data) >= ALL_SECTIONS
        # the same save from an old whole-form copy (Quality still empty) is refused, not applied
        stale = {**inst.data, "checklist_quality": {}, "risks_quality": []}
        with pytest.raises(FormError) as ei:
            await save_instance(s, inst, stale, karl)
        assert ei.value.status == 403 and ei.value.extra["sections"] == ["checklist_quality", "risks_quality"]


async def test_sections_without_owner_stay_open_to_everyone(session_factory, seed, feasibility):
    """A definition may mix owned and unowned sections; the six older forms have no owner at all."""
    from app.forms.loader import latest_definitions
    mixed = {"key": "mixed", "version": 1, "title": "Mixed", "cardinality": "single", "sections": [
        {"id": "open", "title": "Open", "kind": "fields", "fields": [{"id": "a", "label": "A", "type": "text"}]},
        {"id": "owned", "title": "Owned", "kind": "fields", "owner_departments": ["Sales"],
         "fields": [{"id": "b", "label": "B", "type": "text"}]}]}
    async with session_factory() as s:
        s.add(FormDefinition(key="mixed", version=1, title="Mixed", implements=None, cardinality="single",
                             gate_items=False, body=mixed))
        await s.commit()
        quinn = await s.get(User, feasibility.quinn)
        for d in await latest_definitions(s):
            if d.key not in (FEASIBILITY, "mixed"):
                assert await locked_sections(s, d.body, seed["project_id"], quinn) == [], d.key
        inst = await create_instance(s, seed["project_id"], "mixed", quinn)
        assert await locked_sections(s, inst.definition.body, inst.project_id, quinn) == ["owned"]
        inst = await save_instance(s, inst, {"open": {"a": "anyone"}, "owned": {}}, quinn)
        assert inst.data["open"] == {"a": "anyone"}
        with pytest.raises(FormError) as ei:
            await save_instance(s, inst, {"open": {"a": "anyone"}, "owned": {"b": "not mine"}}, quinn)
        assert ei.value.status == 403 and ei.value.extra["sections"] == ["owned"]
        # an older form saves for the same user exactly as before
        risk = await create_instance(s, seed["project_id"], "risk_assessment", quinn)
        risk = await save_instance(s, risk, {**risk.data, "risks": [{"gate": "K0/RG1", "risk": "r", "status": "open"}]}, quinn)
        assert risk.data["risks_footer"]["Open"] == 1
        await s.commit()


async def test_api_shows_locked_sections_and_refuses_foreign_changes(client, eng_auth, admin_auth, seed, feasibility):
    url = f"/api/v1/forms/instances/{feasibility.id}"
    mine = await client.get(url, headers=feasibility.karl_auth)
    assert mine.status_code == 200 and set(mine.json()["locked_sections"]) == ALL_SECTIONS - SALES_SECTIONS
    assert (await client.get(url, headers=admin_auth)).json()["locked_sections"] == []
    assert set((await client.get(url, headers=eng_auth)).json()["locked_sections"]) == ALL_SECTIONS
    assert feasibility.data["header"]["project_no"] == "proj"

    data = mine.json()["data"]
    data["checklist_quality"]["q12"] = "No"
    res = await client.patch(url, json={"data": data}, headers=feasibility.karl_auth)
    assert res.status_code == 403, res.text
    assert res.json()["detail"]["sections"] == ["checklist_quality"]
    assert "owner: Quality" in res.json()["detail"]["message"]

    # only the own sections, as the renderer sends them
    own = {sid: mine.json()["data"][sid] for sid in SALES_SECTIONS}
    own["header"]["customer"] = "Brose"
    res = await client.patch(url, json={"data": own}, headers=feasibility.karl_auth)
    assert res.status_code == 200, res.text
    assert res.json()["data"]["header"]["customer"] == "Brose" and set(res.json()["data"]) >= ALL_SECTIONS
    assert set(res.json()["locked_sections"]) == ALL_SECTIONS - SALES_SECTIONS

    # a form without owners reports nothing locked
    lop = await client.post(f"/api/v1/forms/projects/{seed['project_id']}/instances", json={"key": "lop"}, headers=feasibility.quinn_auth)
    assert lop.status_code == 201 and lop.json()["locked_sections"] == []


async def test_either_or_signature_is_filled_by_one_of_its_roles(session_factory, seed, client, admin_auth, feasibility):
    """PM or Sales sign the feasibility form: one signature, by either role. On a form with
    section owners a role is signed by who holds its department on this project's team."""
    from app.forms.service import load_instance
    await _save_as(session_factory, feasibility.id, feasibility.karl,
                   lambda d: d["conclusion"].update(result="Feasible. Changes recommended."))
    cody_id, _ = await _member(session_factory, client, admin_auth, seed, "cody", "Project Manager", "responsible")
    async with session_factory() as s:
        karl, udo = await s.get(User, feasibility.karl), await s.get(User, feasibility.udo)
        cody = await s.get(User, cody_id)
        eng = await s.get(User, seed["engineer_id"])     # a Project Manager member who is not on the team
        adm = await s.get(User, seed["admin_id"])
        inst = await load_instance(s, feasibility.id)
        with pytest.raises(FormError) as ei:
            await sign_instance(s, inst, "sales", karl)
        assert ei.value.status == 409                     # not submitted yet
        inst = await submit_instance(s, inst, karl)
        await s.commit()
        item = (await s.execute(select(SepWorkItem).join(SepGate).where(
            SepWorkItem.project_id == seed["project_id"], SepGate.code == "K0/RG1", SepWorkItem.item_no == 1))).scalar_one()
        assert item.status == "done" and item.remark == "via form New Project Team Feasibility Agreement"
        assert signatures_state(inst) == {"pm|sales": None}

        for role in ("pm|sales", "quality", "md", ""):     # the entry itself and roles outside it are no role to sign as
            with pytest.raises(FormError) as ei:
                await sign_instance(s, inst, role, karl)
            assert ei.value.status == 400 and "pm, sales" in ei.value.detail
        for role, who in (("sales", "Sales"), ("pm", "Project Manager")):   # Quality is neither
            with pytest.raises(FormError) as ei:
                await sign_instance(s, inst, role, udo)
            assert ei.value.status == 403 and ei.value.detail == SIGN_REFUSAL.format(who, role.upper())
        with pytest.raises(FormError) as ei:
            await sign_instance(s, inst, "pm", karl)       # Sales is not a Project Manager
        assert ei.value.status == 403
        with pytest.raises(FormError) as ei:
            await sign_instance(s, inst, "pm", eng)        # in the department, not on this project's team
        assert ei.value.status == 403 and ei.value.detail == SIGN_REFUSAL.format("Project Manager", "PM")

        inst = await sign_instance(s, inst, "sales", karl)
        await s.commit()
        state = signatures_state(inst)
        assert list(state) == ["pm|sales"]
        assert state["pm|sales"]["user_id"] == karl.id and state["pm|sales"]["role"] == "sales"
        # the one signature is in: the other role does not sign on top
        with pytest.raises(FormError) as ei:
            await sign_instance(s, inst, "pm", cody)
        assert ei.value.status == 409 and ei.value.detail == "SALES has already signed"

        # reopen clears it; this time the Project Manager signs
        inst = await reopen_instance(s, inst, adm)
        assert signatures_state(inst) == {"pm|sales": None}
        inst = await submit_instance(s, inst, karl)
        inst = await sign_instance(s, inst, "pm", cody)
        await s.commit()
        assert signatures_state(inst)["pm|sales"]["role"] == "pm"
        assert signatures_state(inst)["pm|sales"]["user_id"] == cody.id


async def test_single_role_signatures_are_unchanged(session_factory, seed, client, eng_auth):
    """A plain role entry keeps its key, its checks and its messages."""
    await _activate_sep(client, eng_auth, seed["project_id"])
    await _seed_defs(session_factory)
    eng, adm = await _user(session_factory, seed["engineer_id"]), await _user(session_factory, seed["admin_id"])
    async with session_factory() as s:
        inst = await create_instance(s, seed["project_id"], "project_legitimization", eng)
        data = dict(inst.data); data["header"]["project_title"] = "P"; data["budget"] = [{"item": "Tooling", "budget": 1}]
        inst = await submit_instance(s, await save_instance(s, inst, data, eng), eng)
        with pytest.raises(FormError) as ei:
            await sign_instance(s, inst, "sales", eng)
        assert ei.value.status == 400 and ei.value.detail == "Role must be one of: md, pm"
        inst = await sign_instance(s, inst, "pm", eng)
        with pytest.raises(FormError) as ei:
            await sign_instance(s, inst, "pm", adm)
        assert ei.value.status == 409 and ei.value.detail == "PM has already signed"
        state = signatures_state(inst)
        assert list(state) == ["md", "pm"] and state["md"] is None
        assert state["pm"]["user_id"] == eng.id and state["pm"]["role"] == "pm"


async def test_api_either_or_signature_and_pdf(client, eng_auth, admin_auth, seed, feasibility):
    url = f"/api/v1/forms/instances/{feasibility.id}"
    res = await client.post(f"{url}/submit", headers=feasibility.karl_auth)
    assert res.status_code == 422 and res.json()["detail"]["missing"] == ["conclusion.result"]
    own = {sid: feasibility.data[sid] for sid in SALES_SECTIONS}
    own["conclusion"]["result"] = "Feasible. Product can be produced as specified with no revisions."
    assert (await client.patch(url, json={"data": own}, headers=feasibility.karl_auth)).status_code == 200
    res = await client.post(f"{url}/submit", headers=feasibility.karl_auth)
    assert res.status_code == 200 and res.json()["signatures"] == {"pm|sales": None}

    res = await client.post(f"{url}/sign", json={"role": "sales"}, headers=feasibility.udo_auth)
    assert res.status_code == 403 and res.json()["detail"] == SIGN_REFUSAL.format("Sales", "SALES")
    # a Project Manager member who is not on this project's team
    res = await client.post(f"{url}/sign", json={"role": "pm"}, headers=eng_auth)
    assert res.status_code == 403 and res.json()["detail"] == SIGN_REFUSAL.format("Project Manager", "PM")
    res = await client.post(f"{url}/sign", json={"role": "Sales"}, headers=feasibility.karl_auth)
    assert res.status_code == 200, res.text
    sig = res.json()["signatures"]["pm|sales"]
    assert sig["user_name"] == "Karl" and sig["role"] == "sales"
    res = await client.post(f"{url}/sign", json={"role": "pm"}, headers=admin_auth)
    assert res.status_code == 409 and res.json()["detail"] == "SALES has already signed"

    # the form shows on its gate item, done; the PDF renders with the signature block
    sep = (await client.get(f"/api/v1/sep/projects/{seed['project_id']}", headers=eng_auth)).json()
    item1 = next(i for i in sep["gates"][0]["items"] if i["item_no"] == 1)
    assert item1["status"] == "done"
    assert item1["form"] == {"key": FEASIBILITY, "title": "New Project Team Feasibility Agreement",
                             "instance_id": feasibility.id, "status": "submitted"}
    res = await client.get(f"{url}/export.pdf", headers=eng_auth)
    assert res.status_code == 200 and res.content[:4] == b"%PDF"


async def test_submit_and_reopen_belong_to_the_owners_of_what_must_be_complete(session_factory, seed, feasibility):
    """A form with owned sections is submitted and reopened by whoever may change every
    section with a required_for_submit path (here the conclusion: Project Manager or Sales
    on the project team), or by an admin. Submit ticks the gate item, so it is not for
    someone who owns no part of the form."""
    from app.forms.service import load_instance
    await _save_as(session_factory, feasibility.id, feasibility.karl,
                   lambda d: d["conclusion"].update(result="Feasible. Changes recommended."))
    async with session_factory() as s:
        inst = await load_instance(s, feasibility.id)
        item = (await s.execute(select(SepWorkItem).join(SepGate).where(
            SepWorkItem.project_id == seed["project_id"], SepGate.code == "K0/RG1", SepWorkItem.item_no == 1))).scalar_one()
        # Quality on the team, Quality off the team, a Project Manager member who is not on the team
        for uid in (feasibility.udo, feasibility.quinn, seed["engineer_id"]):
            with pytest.raises(FormError) as ei:
                await submit_instance(s, inst, await s.get(User, uid))
            assert ei.value.status == 403 and ei.value.detail == SUBMIT_REFUSAL.format("submit")
        await s.refresh(item)
        assert inst.status == "draft" and item.status == "open"

        inst = await submit_instance(s, inst, await s.get(User, feasibility.karl))
        await s.commit()
        await s.refresh(item)
        assert inst.status == "submitted" and item.status == "done"

        with pytest.raises(FormError) as ei:
            await reopen_instance(s, inst, await s.get(User, feasibility.udo))
        assert ei.value.status == 403 and ei.value.detail == SUBMIT_REFUSAL.format("reopen")
        assert inst.status == "submitted"
        inst = await reopen_instance(s, inst, await s.get(User, seed["admin_id"]))
        assert inst.status == "reopened"
        inst = await submit_instance(s, inst, await s.get(User, seed["admin_id"]))
        inst = await reopen_instance(s, inst, await s.get(User, feasibility.karl))
        await s.commit()
        assert inst.status == "reopened"


async def test_forms_without_owned_sections_are_submitted_by_everyone_as_before(session_factory, seed, feasibility):
    """The six older forms name no owner: no new rule for submit and reopen."""
    from app.forms.rights import submit_departments
    from app.forms.loader import latest_definitions
    async with session_factory() as s:
        quinn = await s.get(User, feasibility.quinn)
        for d in await latest_definitions(s):
            if d.key != FEASIBILITY:
                assert await submit_departments(s, d.body, seed["project_id"], quinn) == [], d.key
        inst = await create_instance(s, seed["project_id"], "risk_assessment", quinn)
        inst = await submit_instance(s, inst, quinn)
        assert inst.status == "submitted"
        inst = await reopen_instance(s, inst, quinn)
        assert inst.status == "reopened"
        # owned sections but nothing required in them: nobody is singled out, everyone submits
        loose = {"key": "loose", "version": 1, "title": "Loose", "cardinality": "single", "required_for_submit": ["open.a"],
                 "sections": [
                     {"id": "open", "title": "Open", "kind": "fields", "fields": [{"id": "a", "label": "A", "type": "text"}]},
                     {"id": "owned", "title": "Owned", "kind": "fields", "owner_departments": ["Sales"],
                      "fields": [{"id": "b", "label": "B", "type": "text"}]}]}
        assert await submit_departments(s, loose, seed["project_id"], quinn) == []
        # two required sections of different owners: each department is named to whoever holds neither
        both = {**loose, "required_for_submit": ["owned.b", "also.c"], "sections": loose["sections"] + [
            {"id": "also", "title": "Also", "kind": "fields", "owner_departments": ["Quality", "Sales"],
             "fields": [{"id": "c", "label": "C", "type": "text"}]}]}
        assert await submit_departments(s, both, seed["project_id"], quinn) == ["Sales", "Quality"]
        assert await submit_departments(s, both, seed["project_id"], await s.get(User, feasibility.udo)) == ["Sales"]
        assert await submit_departments(s, both, seed["project_id"], await s.get(User, feasibility.karl)) == []
        await s.commit()


async def test_api_names_the_owners_and_who_may_submit(client, eng_auth, admin_auth, seed, feasibility, session_factory):
    from tests.conftest import make_department_member
    url = f"/api/v1/forms/instances/{feasibility.id}"
    # quinn becomes the Quality responsible next to the backup udo; nobody holds Purchasing, a retired department
    quality = await make_department_member(session_factory, feasibility.quinn, "Quality")
    r = await client.put(f"/api/v1/projects/{seed['project_id']}/team", headers=admin_auth,
                         json={"department_id": quality, "user_id": feasibility.quinn})
    assert r.status_code == 200, r.text
    got = (await client.get(url, headers=feasibility.udo_auth)).json()
    owners = got["section_owners"]
    assert set(owners) == ALL_SECTIONS
    assert owners["checklist_quality"] == [{"department": "Quality", "people": ["Quinn", "Udo"]}]   # responsible first
    assert owners["header"] == [{"department": "Project Manager", "people": []}, {"department": "Sales", "people": ["Karl"]}]
    assert owners["checklist_purchasing"] == [{"department": "Purchasing", "people": []}]
    assert owners["risks_operations"] == [{"department": "Management", "people": []}]
    assert got["can_submit"] is False and set(got["locked_sections"]) == ALL_SECTIONS - QUALITY_SECTIONS
    assert (await client.get(url, headers=feasibility.karl_auth)).json()["can_submit"] is True
    assert (await client.get(url, headers=admin_auth)).json()["can_submit"] is True
    assert (await client.get(url, headers=eng_auth)).json()["can_submit"] is False

    # a responsible who left the department is no owner any more: the seat reads as held by the backup alone
    from sqlalchemy import delete
    from app.models.workflow import UserDepartment
    async with session_factory() as s:
        await s.execute(delete(UserDepartment).where(UserDepartment.user_id == feasibility.quinn))
        await s.commit()
    owners = (await client.get(url, headers=feasibility.udo_auth)).json()["section_owners"]
    assert owners["checklist_quality"] == [{"department": "Quality", "people": ["Udo"]}]

    # submit and reopen over the API: refused with the sentence, allowed for Sales on the team
    res = await client.post(f"{url}/submit", headers=feasibility.udo_auth)
    assert res.status_code == 403 and res.json()["detail"] == SUBMIT_REFUSAL.format("submit")
    own = {sid: got["data"][sid] for sid in SALES_SECTIONS}
    own["conclusion"]["result"] = "Feasible. Changes recommended."
    assert (await client.patch(url, json={"data": own}, headers=feasibility.karl_auth)).status_code == 200
    res = await client.post(f"{url}/submit", headers=feasibility.karl_auth)
    assert res.status_code == 200 and res.json()["status"] == "submitted" and res.json()["can_submit"] is True
    res = await client.post(f"{url}/reopen", headers=feasibility.udo_auth)
    assert res.status_code == 403 and res.json()["detail"] == SUBMIT_REFUSAL.format("reopen")
    assert (await client.post(f"{url}/reopen", headers=feasibility.karl_auth)).status_code == 200

    # a form without owners answers with nothing locked, no owners and submit for everyone
    lop = (await client.post(f"/api/v1/forms/projects/{seed['project_id']}/instances", json={"key": "lop"},
                             headers=feasibility.udo_auth)).json()
    assert (lop["locked_sections"], lop["section_owners"], lop["can_submit"]) == ([], {}, True)
    assert (await client.post(f"/api/v1/forms/instances/{lop['id']}/submit", headers=feasibility.udo_auth)).status_code == 200


async def test_viewer_cannot_save_and_a_department_member_is_no_viewer(client, admin_auth, seed, feasibility, session_factory):
    """Pins today's role rule for an owned section (app/dependencies/auth.py, not changed here).
    The app role is worked out on every request: without plm2_Admin a user writes only as a
    member of an active department, otherwise they are a viewer and every write is refused
    before the forms code runs. So the owner of a section is never a viewer while the
    membership stands, and a viewer is never a live owner."""
    from sqlalchemy import delete
    from tests.conftest import login
    from app.models.workflow import UserDepartment
    url = f"/api/v1/forms/instances/{feasibility.id}"
    udo_plain = await login(client, "udo@test.io", admin=False)      # a token without plm2_Admin
    data = (await client.get(url, headers=udo_plain)).json()
    own = {sid: data["data"][sid] for sid in QUALITY_SECTIONS}
    own["checklist_quality"]["q12"] = "Yes"
    res = await client.patch(url, json={"data": own}, headers=udo_plain)
    assert res.status_code == 200 and res.json()["data"]["checklist_quality"]["q12"] == "Yes"

    # the same person without the department: a viewer. The team seat is stale, the section locked, writes refused.
    async with session_factory() as s:
        await s.execute(delete(UserDepartment).where(UserDepartment.user_id == feasibility.udo))
        await s.commit()
    got = await client.get(url, headers=udo_plain)
    assert got.status_code == 200 and set(got.json()["locked_sections"]) == ALL_SECTIONS
    assert got.json()["section_owners"]["checklist_quality"] == [{"department": "Quality", "people": []}]
    own["checklist_quality"]["q13"] = "Yes"
    res = await client.patch(url, json={"data": own}, headers=udo_plain)
    assert res.status_code == 403 and res.json()["detail"] == "plm2_Viewer is read-only"
    assert (await client.get(url, headers=admin_auth)).json()["data"]["checklist_quality"] == {"q12": "Yes"}


def test_pdf_layout_helpers():
    """What the feasibility PDF needed to read well: questions on one line where the page
    allows, table columns sized like the screen, the either-or signature spelled out."""
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.lib.units import mm
    from app.forms.pdf import USABLE_WIDTH, _column_widths, _label_width, _signature_line
    style = getSampleStyleSheet()["BodyText"]
    assert _label_width([{"label": "Customer"}, {"label": "SOP"}], style) == 60 * mm
    assert _label_width([], style) == 60 * mm
    assert 60 * mm < _label_width([{"label": "12. Is statistical process control required on the product?"}], style) < 0.6 * USABLE_WIDTH
    assert _label_width([{"label": "x" * 400}], style) == 0.6 * USABLE_WIDTH
    cols = [{"label": "Potential risk", "type": "multiline", "width": 3}, {"label": "Probability", "type": "choice"},
            {"label": "Exposure", "type": "text"}]
    widths = _column_widths(cols, style)
    assert sum(widths) == pytest.approx(USABLE_WIDTH) and widths[0] > widths[2] > widths[1]
    crowded = _column_widths([{"label": "A long column header", "type": "text"}] * 40, style)
    assert sum(crowded) == pytest.approx(USABLE_WIDTH)
    sig = {"user_name": "Karl Limburg", "at": "2026-12-02T16:30:12.123456", "role": "sales"}
    assert _signature_line("pm|sales", sig) == "PM or SALES: Karl Limburg as SALES, 2026-12-02 16:30"
    assert _signature_line("pm|sales", None) == "PM or SALES: pending"
    assert _signature_line("pm", {**sig, "role": "pm"}) == "PM: Karl Limburg, 2026-12-02 16:30"


async def test_signing_a_form_with_owners_needs_the_seat_on_this_project(
        client, eng_auth, admin_auth, seed, feasibility, session_factory):
    """The Project Manager or Sales seat of THIS project (responsible or backup, live member),
    or an admin, signs. A form without owners keeps the department check."""
    from sqlalchemy import delete
    from app.forms.rights import may_sign_on_team
    from app.models import Plant, Project
    from app.models.workflow import Department, UserDepartment
    url = f"/api/v1/forms/instances/{feasibility.id}"
    steven, steven_auth = await _member(session_factory, client, admin_auth, seed, "steven", "Project Manager", "backup")
    lara, lara_auth = await _member(session_factory, client, admin_auth, seed, "lara", "Sales")
    # lara is in Sales and is the Sales responsible of ANOTHER project
    async with session_factory() as s:
        other = Project(plant_id=(await s.execute(select(Plant.id))).scalars().first(), name="Other", code="other", status="active")
        s.add(other)
        await s.commit()
        sales = (await s.execute(select(Department.id).where(Department.name == "Sales"))).scalar_one()
    r = await client.put(f"/api/v1/projects/{other.id}/team", headers=admin_auth, json={"department_id": sales, "user_id": lara})
    assert r.status_code == 200, r.text

    # what the panel is told: the roles the reader may sign as
    async def sign_roles(auth):
        return (await client.get(url, headers=auth)).json()["sign_roles"]
    assert await sign_roles(feasibility.karl_auth) == ["sales"]
    assert await sign_roles(steven_auth) == ["pm"]
    assert await sign_roles(admin_auth) == ["pm", "sales"]
    assert await sign_roles(feasibility.udo_auth) == await sign_roles(lara_auth) == await sign_roles(eng_auth) == []

    own = {sid: feasibility.data[sid] for sid in SALES_SECTIONS}
    own["conclusion"]["result"] = "Feasible. Changes recommended."
    assert (await client.patch(url, json={"data": own}, headers=feasibility.karl_auth)).status_code == 200
    assert (await client.post(f"{url}/submit", headers=feasibility.karl_auth)).status_code == 200
    for auth, role, who in ((lara_auth, "sales", "Sales"), (eng_auth, "pm", "Project Manager"),
                            (feasibility.karl_auth, "pm", "Project Manager"), (steven_auth, "sales", "Sales")):
        res = await client.post(f"{url}/sign", json={"role": role}, headers=auth)
        assert res.status_code == 403 and res.json()["detail"] == SIGN_REFUSAL.format(who, role.upper())
    # the backup holds the seat too
    res = await client.post(f"{url}/sign", json={"role": "pm"}, headers=steven_auth)
    assert res.status_code == 200 and res.json()["signatures"]["pm|sales"]["user_name"] == "Steven"

    async with session_factory() as s:
        steven_user, admin = await s.get(User, steven), await s.get(User, seed["admin_id"])
        assert await may_sign_on_team(s, seed["project_id"], "pm", steven_user)
        assert not await may_sign_on_team(s, other.id, "pm", steven_user)
        assert await may_sign_on_team(s, other.id, "sales", admin) and await may_sign_on_team(s, other.id, "md", steven_user)
        # a seat whose holder left the department is no seat
        await s.execute(delete(UserDepartment).where(UserDepartment.user_id == steven))
        await s.commit()
        assert not await may_sign_on_team(s, seed["project_id"], "pm", steven_user)

    # the same engineer signs a form without owners as PM: any Project Manager member, as before
    inst = (await client.post(f"/api/v1/forms/projects/{seed['project_id']}/instances",
                              json={"key": "project_legitimization"}, headers=eng_auth)).json()
    assert "sign_roles" not in inst
    data = inst["data"]; data["header"]["project_title"] = "P"; data["budget"] = [{"item": "Tooling", "budget": 5}]
    assert (await client.patch(f"/api/v1/forms/instances/{inst['id']}", json={"data": data}, headers=eng_auth)).status_code == 200
    assert (await client.post(f"/api/v1/forms/instances/{inst['id']}/submit", headers=eng_auth)).status_code == 200
    res = await client.post(f"/api/v1/forms/instances/{inst['id']}/sign", json={"role": "pm"}, headers=eng_auth)
    assert res.status_code == 200 and res.json()["signatures"]["pm"]["user_name"] == "Engineer"
    res = await client.post(f"/api/v1/forms/instances/{inst['id']}/sign", json={"role": "pm"}, headers=feasibility.udo_auth)
    assert res.status_code in (403, 409)


async def test_a_no_on_a_starred_question_needs_a_comment_on_submit(client, admin_auth, seed, feasibility, session_factory):
    """comment_if_no: the submit answer names the comments field and the questions that say No."""
    url = f"/api/v1/forms/instances/{feasibility.id}"

    def answers(d):
        d["conclusion"]["result"] = "Feasible. Changes recommended."
        d["checklist_pm"].update(q2="Yes", q4="No", q7="No", q8="No", comments="   ")   # q4 has no star
        d["checklist_quality"].update(q14="Yes", q15="No", comments="Cpk 1.1 on the clip towers")
        d["checklist_logistics"].update(q20="No")

    await _save_as(session_factory, feasibility.id, seed["admin_id"], answers)
    res = await client.post(f"{url}/submit", headers=feasibility.karl_auth)
    assert res.status_code == 422 and res.json()["detail"]["message"] == "Form is incomplete"
    assert res.json()["detail"]["missing"] == ["checklist_pm.comments (No on q7, q8)", "checklist_logistics.comments (No on q20)"]
    assert (await client.get(url, headers=admin_auth)).json()["status"] == "draft"

    def comments(d):
        d["checklist_pm"]["comments"] = "Tooling cost above the usual level, see RFQ 25."
        d["checklist_logistics"]["comments"] = "New route to the customer plant."

    await _save_as(session_factory, feasibility.id, seed["admin_id"], comments)
    res = await client.post(f"{url}/submit", headers=feasibility.karl_auth)
    assert res.status_code == 200 and res.json()["status"] == "submitted"
