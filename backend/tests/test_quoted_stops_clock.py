"""Christoph 2026-12-11: once the offer is out (status quoted) and the
customer has not decided yet (customer_response pending or negotiating),
the change is closed from KTX's side and the clock stops:

- the "Record the customer answer" row stays (Sales enters the answer) but
  is never overdue, late, urgent or escalated;
- no stage line, no passed deadline in the overdue digest, the managers'
  "Late in my departments", the lead's "Overdue" group or the change digest;
- the need-by (release) date does not turn the change red (deadline_state
  'waiting', no deadline alert from the sweep).
Negative: a change in quoting past its quote deadline is late and
escalated as before (Sales still owes the offer); a quoted change the
customer accepted runs on the normal clock again (KTX owes the next step)."""
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select

from app.core.config import get_settings
from app.models.change import ChangeRequest
from app.models.notification import Notification
from app.models.workflow import Department, UserDepartment
from app.services import due_rules
from tests.conftest import ENGINEER_PASSWORD, login

pytestmark = pytest.mark.asyncio

LONG_AGO = timedelta(days=40)


@pytest.fixture
async def sales(session_factory, seed):
    """A Sales member (the Sales contact of the changes below)."""
    from app.auth.security import get_password_hash
    from app.models.entities import User
    async with session_factory() as s:
        d = Department(name="Sales", flow_type="action", is_active=True,
                       can_start_change=True)
        s.add(d)
        await s.flush()
        u = User(organization_id=seed["org_id"], username="sales", email="sales@test.io",
                 full_name="Sally Sales",
                 hashed_password=get_password_hash("role-secret-1"),
                 role="engineer", is_active=True, mfa_enabled=False)
        s.add(u)
        await s.flush()
        s.add(UserDepartment(user_id=u.id, department_id=d.id))
        await s.commit()
        return {"user_id": u.id, "dept_id": d.id}


async def _change(session_factory, seed, sales, number, **kw):
    now = datetime.utcnow()
    values = dict(change_number=number, title="t", reason="r",
                  change_type="physical_part", project_id=seed["project_id"],
                  raised_by=seed["admin_id"], customer_relevant=True,
                  sales_owner_id=sales["user_id"],
                  lead_id=seed["admin_id"], priority="critical",
                  created_at=now - LONG_AGO,
                  required_by_date=now - timedelta(days=20),
                  release_due_date=now - timedelta(days=5))
    values.update(kw)
    async with session_factory() as s:
        c = ChangeRequest(**values)
        s.add(c)
        await s.commit()
        return c.id


def _quoted(**kw):
    now = datetime.utcnow()
    return {"status": "quoted", "quoted_at": now - timedelta(days=30),
            "customer_response": "pending", **kw}


async def _rows(client, kind):
    auth = await login(client, "sales@test.io", ENGINEER_PASSWORD)
    res = await client.get("/api/v1/changes/my-tasks", headers=auth)
    assert res.status_code == 200, res.text
    return [t for t in res.json() if t["kind"] == kind]


# --- the rule itself -------------------------------------------------------

@pytest.mark.parametrize("answer,waits", [
    (None, True), ("pending", True), ("negotiating", True),
    ("accepted", False), ("declined", False)])
async def test_waits_on_customer_only_while_the_customer_has_not_decided(answer, waits):
    c = ChangeRequest(status="quoted", customer_response=answer)
    assert due_rules.waits_on_customer(c) is waits


async def test_quoting_never_waits_on_the_customer():
    assert not due_rules.waits_on_customer(
        ChangeRequest(status="quoting", customer_response="pending"))


# --- My Tasks ---------------------------------------------------------------

@pytest.mark.parametrize("answer", ["pending", "negotiating"])
async def test_customer_answer_row_is_info_only(client, session_factory, seed, sales, answer):
    extra = ({"customer_next_contact": datetime.utcnow() - timedelta(days=10)}
             if answer == "negotiating" else {})
    cid = await _change(session_factory, seed, sales, "C-Q-1",
                        **_quoted(customer_response=answer, **extra))
    rows = [r for r in await _rows(client, "customer_response") if r["change_id"] == cid]
    assert len(rows) == 1                      # still there: Sales enters the answer
    row = rows[0]
    assert row["overdue"] is False
    assert row["late"] is False
    assert row["urgent"] is False              # priority critical does not make it urgent
    assert row["escalation"] is None
    assert row["waits_on_customer"] is True


async def test_quoting_past_the_quote_deadline_stays_late(client, session_factory, seed, sales):
    cid = await _change(session_factory, seed, sales, "C-Q-2", status="quoting",
                        release_due_date=None)
    rows = [r for r in await _rows(client, "create_quote") if r["change_id"] == cid]
    assert len(rows) == 1
    row = rows[0]
    assert row["overdue"] is True and row["late"] is True
    assert row["escalation"] == "digest"
    assert not row.get("waits_on_customer")


# --- the change's deadline ----------------------------------------------------

async def test_need_by_of_a_waiting_quoted_change_is_not_red(session_factory, seed, sales):
    from app.services.change_service import ChangeService
    waiting = await _change(session_factory, seed, sales, "C-Q-3", **_quoted())
    accepted = await _change(session_factory, seed, sales, "C-Q-4",
                             **_quoted(customer_response="accepted"))
    quoting = await _change(session_factory, seed, sales, "C-Q-5", status="quoting",
                            release_due_date=None)
    async with session_factory() as s:
        assert await ChangeService.deadline_state(s, await s.get(ChangeRequest, waiting)) == "waiting"
        assert await ChangeService.deadline_state(s, await s.get(ChangeRequest, accepted)) == "overdue"
        assert await ChangeService.deadline_state(s, await s.get(ChangeRequest, quoting)) == "overdue"


async def test_change_api_serves_the_waiting_state(client, session_factory, seed, sales):
    cid = await _change(session_factory, seed, sales, "C-Q-6", **_quoted())
    res = await client.get(f"/api/v1/changes/{cid}",
                           headers=await login(client, "admin@test.io"))
    assert res.status_code == 200, res.text
    assert res.json()["deadline_state"] == "waiting"


# --- digests and escalations ------------------------------------------------

async def test_overdue_digest_skips_a_waiting_quoted_change(session_factory, seed, sales):
    from app.services.overdue_digest import late_entries
    waiting = await _change(session_factory, seed, sales, "C-Q-7", **_quoted())
    quoting = await _change(session_factory, seed, sales, "C-Q-8", status="quoting",
                            release_due_date=None)
    async with session_factory() as s:
        changes = {c.id: c for c in (await s.execute(select(ChangeRequest))).scalars()}
        entries = await late_entries(s, changes, datetime.utcnow())
    assert not [e for e in entries if e["change_id"] == waiting]
    kinds = {e["kind"] for e in entries if e["change_id"] == quoting}
    assert kinds == {"stage", "deadline"}


async def test_digest_mail_and_department_view_leave_it_out(
        session_factory, seed, sales, monkeypatch):
    from app.services.notification_sweep import run_notification_sweep
    from app.services.overdue_digest import late_in_departments
    monkeypatch.setattr(get_settings(), "overdue_digest_recipients", "admin")
    await _change(session_factory, seed, sales, "C-Q-9", **_quoted())
    await _change(session_factory, seed, sales, "C-Q-10", status="quoting",
                  release_due_date=None)
    async with session_factory() as s:
        await run_notification_sweep(s)
        await s.commit()
        digest = (await s.execute(select(Notification).where(
            Notification.kind == "overdue_digest"))).scalars().all()
        assert len(digest) == 1
        assert "C-Q-10" in digest[0].body and "C-Q-9" not in digest[0].body
        rows = await late_in_departments(s, [sales["dept_id"]])
        assert {r["change_number"] for r in rows} == {"C-Q-10"}


async def test_no_deadline_alert_for_a_waiting_quoted_change(session_factory, seed, sales):
    from app.services.notification_sweep import run_notification_sweep
    waiting = await _change(session_factory, seed, sales, "C-Q-11", **_quoted())
    async with session_factory() as s:
        await run_notification_sweep(s)
        await s.commit()
        alerts = (await s.execute(select(Notification).where(
            Notification.kind.like("deadline_%"),
            Notification.link == f"/changes/{waiting}"))).scalars().all()
        assert alerts == []


async def test_lead_overdue_group_leaves_it_out(client, session_factory, seed, sales):
    from tests.conftest import make_department_member
    await make_department_member(session_factory, seed["admin_id"], "Lead Desk")
    waiting = await _change(session_factory, seed, sales, "C-Q-12", **_quoted())
    quoting = await _change(session_factory, seed, sales, "C-Q-13", status="quoting",
                            release_due_date=None)
    res = await client.get("/api/v1/changes/my-escalations",
                           headers=await login(client, "admin@test.io"))
    assert res.status_code == 200, res.text
    ids = {r["change_id"] for r in res.json()}
    assert waiting not in ids
    assert quoting in ids


async def test_change_digest_line_is_a_wait_not_an_alarm(session_factory, seed, sales):
    from app.services.change_digest import change_lines
    cid = await _change(session_factory, seed, sales, "C-Q-14", **_quoted())
    async with session_factory() as s:
        c = await s.get(ChangeRequest, cid)
        line = (await change_lines(s, [c], datetime.utcnow())).get(cid, "")
    assert "waiting on the customer" in line
    assert "overdue" not in line and "late" not in line and "at risk" not in line


# --- KPI counters -----------------------------------------------------------

async def test_kpi_and_report_counters_leave_it_out(client, session_factory, seed, sales):
    waiting = await _change(session_factory, seed, sales, "C-Q-15", **_quoted())
    accepted = await _change(session_factory, seed, sales, "C-Q-16",
                             **_quoted(customer_response="accepted"))
    quoting = await _change(session_factory, seed, sales, "C-Q-17", status="quoting",
                            release_due_date=None)
    auth = await login(client, "admin@test.io")
    res = await client.get("/api/v1/reports/ecr-kpis", headers=auth)
    assert res.status_code == 200, res.text
    body = res.json()
    still_open = {r["id"] for r in body["late"] if r["done"] is None}
    assert still_open == {accepted, quoting}
    assert body["implementation"]["open_overdue"] == 1
    assert body["rfq"]["open_overdue"] == 1
    res = await client.get("/api/v1/reports/workload", headers=auth)
    assert res.status_code == 200, res.text
    at_risk = {r["id"] for r in res.json()["at_risk_changes"]}
    assert waiting not in at_risk and quoting in at_risk


async def test_department_manager_endpoint_leaves_it_out(client, session_factory, seed, sales):
    await _change(session_factory, seed, sales, "C-Q-18", **_quoted())
    await _change(session_factory, seed, sales, "C-Q-19", status="quoting",
                  release_due_date=None)
    async with session_factory() as s:
        (await s.get(Department, sales["dept_id"])).manager_id = sales["user_id"]
        await s.commit()
    res = await client.get("/api/v1/changes/my-department-escalations",
                           headers=await login(client, "sales@test.io", ENGINEER_PASSWORD))
    assert res.status_code == 200, res.text
    assert {r["change_number"] for r in res.json()["items"]} == {"C-Q-19"}


async def test_back_in_quoting_runs_the_clock_again(client, session_factory, seed, sales):
    """A new offer version is being built: the earlier quoted_at stays, the
    need-by and the Sales row count again."""
    from app.services.change_service import ChangeService
    cid = await _change(session_factory, seed, sales, "C-Q-20",
                        **_quoted(status="quoting"))
    async with session_factory() as s:
        assert await ChangeService.deadline_state(
            s, await s.get(ChangeRequest, cid)) == "overdue"
    row = next(r for r in await _rows(client, "create_quote") if r["change_id"] == cid)
    assert row["late"] is True and row["escalation"] == "digest"
