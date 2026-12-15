"""Shared test fixtures: isolated SQLite DB per test, app client, seeded users."""
import logging
import re
from datetime import datetime, timedelta

import pytest
import pytest_asyncio
from httpx import AsyncClient, ASGITransport
from jose import jwt as _jwt
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker

from app.core.config import get_settings
from app.main import app
from app.models import get_db
from app.models.database import Base
from app.models.entities import Organization, Plant, Project, User
from app.auth.security import get_password_hash

# app.main runs logging.basicConfig(level=DEBUG) on import, so every aiosqlite
# operation logs a DEBUG line to stderr (~0.8 MB per test). pytest captures it
# and keeps it on each passed test's report for the whole session, so an xdist
# worker grew by ~1-2 MB per test until the machine ran out of memory. Tests
# only need warnings and errors.
logging.getLogger().setLevel(logging.WARNING)

# The seeded users are local accounts; outside the tests only hub accounts
# count as department members (migration 150, hub_departments.member_clause).
# Tests about that rule turn it off with monkeypatch.
get_settings().local_users_as_members = True

ADMIN_PASSWORD = "admin-secret-1"
ENGINEER_PASSWORD = "eng-secret-12"
# ECR-solid §7 (COMMERCIAL_V2): a customer answer carries its evidence; the
# legacy tests answer with these (test_ecr_solid_commercial pins the rules).
ACCEPT_EVIDENCE = {"ref": "PO 4500123456", "po_match": "yes", "confirm_total": True}
DECLINE_EVIDENCE = {"ref": "Mail 2026-10-14 customer declined"}


@pytest.fixture(autouse=True)
def _quality_signoff_required(monkeypatch):
    """The suites written for the two-signature rule run with it on; prod
    runs with QUALITY_SIGNOFF_REQUIRED off since 2026-12-15 (tested in
    test_quality_signoff_optional.py, which switches it off)."""
    from app.services import cm_switches
    monkeypatch.setattr(cm_switches, "QUALITY_SIGNOFF_REQUIRED", True)


@pytest_asyncio.fixture
async def db_engine(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/test.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield engine
    await engine.dispose()
    # Each mapper keeps an LRU of compiled INSERT/UPDATE/DELETE statements
    # keyed by the engine's dialect. A new engine per test means a new dialect
    # per test, so the old entries (and the dialect they pin) are never hit
    # again but stay in memory until the LRU fills (~150 per mapper, ~100
    # mappers). Drop them with the engine.
    for mapper in Base.registry.mappers:
        mapper._compiled_cache.clear()


@pytest_asyncio.fixture
async def session_factory(db_engine):
    return async_sessionmaker(db_engine, expire_on_commit=False)


@pytest_asyncio.fixture
async def seed(session_factory):
    """Org, plant, project, and three users (admin, engineer, inactive)."""
    async with session_factory() as s:
        org = Organization(name="Test Org", code="test-org", is_active=True)
        s.add(org)
        await s.flush()

        plant = Plant(organization_id=org.id, name="Plant", code="plant", location="DE", is_active=True)
        s.add(plant)
        await s.flush()

        project = Project(plant_id=plant.id, name="Project", code="proj", status="active")
        s.add(project)
        await s.flush()

        admin = User(
            organization_id=org.id, username="admin", email="admin@test.io",
            full_name="Admin", hashed_password=get_password_hash(ADMIN_PASSWORD),
            role="admin", is_active=True, mfa_enabled=False,
        )
        engineer = User(
            organization_id=org.id, username="eng", email="eng@test.io",
            full_name="Engineer", hashed_password=get_password_hash(ENGINEER_PASSWORD),
            role="engineer", is_active=True, mfa_enabled=False,
        )
        inactive = User(
            organization_id=org.id, username="ghost", email="ghost@test.io",
            full_name="Ghost", hashed_password=get_password_hash("ghost-secret-1"),
            role="viewer", is_active=False, mfa_enabled=False,
        )
        s.add_all([admin, engineer, inactive])
        await s.commit()

        return {
            "org_id": org.id,
            "project_id": project.id,
            "admin_id": admin.id,
            "engineer_id": engineer.id,
            "inactive_id": inactive.id,
        }


@pytest_asyncio.fixture
async def client(session_factory, seed):
    async def override_get_db():
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_db] = override_get_db
    transport = ASGITransport(app=app)
    async with _LeadKeepingClient(transport=transport, base_url="http://test") as c:
        c.session_factory = session_factory
        yield c
    app.dependency_overrides.clear()


KEEP_LEAD_RULE = "X-Test-Keep-Lead-Rule"


class _LeadKeepingClient(AsyncClient):
    """Spec §16: POST /changes ignores lead_id unless the caller is Project
    Management or an admin (the capturer never names the lead). Most tests
    create a change as the engineer with a lead in the body because they
    are about something else; for those the lead is assigned right after,
    as the admin, the way Project Management would. A test about the rule
    itself sends KEEP_LEAD_RULE and sees the real answer."""

    async def post(self, url, *args, **kwargs):
        headers = kwargs.get("headers") or {}
        keep_rule = KEEP_LEAD_RULE in headers
        if keep_rule:
            kwargs["headers"] = {k: v for k, v in headers.items() if k != KEEP_LEAD_RULE}
        res = await super().post(url, *args, **kwargs)
        body = kwargs.get("json")
        if (not keep_rule and str(url).rstrip("/") == "/api/v1/changes"
                and isinstance(body, dict) and body.get("lead_id") is not None
                and res.status_code in (200, 201)
                and res.json().get("lead_id") is None):
            fix = await super().patch(f"/api/v1/changes/{res.json()['id']}",
                                      json={"lead_id": body["lead_id"]},
                                      headers=_mint_cookie("admin@test.io"))
            if fix.status_code == 200:
                return fix
        return res


def _mint_cookie(email: str, admin: bool = True) -> dict:
    s = get_settings()
    role = "plm2_Admin" if admin else "plm2_Viewer"
    token = _jwt.encode(
        {
            "sub": "1",
            "email": email,
            "username": email.split("@")[0],
            "roles": [{"name": role, "system": s.role_system}],
            "exp": datetime.utcnow() + timedelta(hours=1),
        },
        s.jwt_secret,
        algorithm=s.jwt_algorithm,
    )
    return {"Cookie": f"{s.jwt_cookie_name}={token}"}


async def login(client, email: str, password: str | None = None, admin: bool = True) -> dict:
    # SSO mode: password ignored; returns a Cookie header for the shared JWT.
    return _mint_cookie(email, admin=admin)


async def activate_pending(client, part_id: int) -> None:
    """Spec §17: a new customer major waits for Development's triage. Test
    setups that just need an active index decide it administratively (as
    admin), which activates it."""
    admin = await login(client, "admin@test.io")
    r = await client.get("/api/v1/intakes", params={"part_id": part_id, "waiting": True},
                         headers=admin)
    assert r.status_code == 200, r.text
    for i in r.json()["intakes"]:
        if i["needs_triage"]:
            d = await client.post(f"/api/v1/intakes/{i['id']}/decide", headers=admin,
                                  json={"route": "administrative", "reason": "test setup"})
            assert d.status_code == 200, d.text


async def receive_active(client, part_id: int, headers: dict, **body):
    """POST customer-data, then activate the pending index (activate_pending)."""
    res = await client.post(f"/api/v1/parts/{part_id}/revisions/customer-data",
                            json=body, headers=headers)
    if res.status_code == 201:
        await activate_pending(client, part_id)
    return res


async def post_active(client, url: str, **kwargs):
    """client.post on .../parts/{id}/revisions/customer-data, then activate
    the pending index (activate_pending). Same arguments as client.post."""
    res = await client.post(url, **kwargs)
    if res.status_code == 201:
        m = re.search(r"/parts/(\d+)/revisions/customer-data", url)
        await activate_pending(client, int(m.group(1)))
    return res


async def record_proceed_meeting(session_factory, change_id: int,
                                 dept_ids: list[int] | None = None,
                                 actor_id: int = 1):
    """Insert a decided 'proceed' scoping meeting directly (bypasses the API
    so state-machine tests don't depend on the meeting endpoints)."""
    from datetime import datetime
    from app.models.change import ChangeMeeting
    async with session_factory() as s:
        s.add(ChangeMeeting(
            change_id=change_id, meeting_date=datetime.utcnow(),
            participants=[{"name": "Test PM"}], notes="scope ok",
            decision="proceed", selected_department_ids=dept_ids or [],
            created_by=actor_id, decided_by=actor_id,
            decided_at=datetime.utcnow()))
        await s.commit()


async def insert_legacy_concern(session_factory, change_id: int, *, kind: str,
                                note: str, raised_by: int,
                                department_id: int | None = None) -> int:
    """Write a concern row straight to the table, bypassing the phase rules.

    For rows the API can no longer mint in the state under test: a department
    hold (reject_proposal with a department) during assessment, or a risk row
    sitting on a change that is back in scoping. Everything downstream of such
    rows — Sales answering, the close_question errand, the department hold on
    submit — has to keep working, so the tests that cover those flows seed the
    row the way history left it. Anything testing the raise itself goes
    through the endpoint.
    """
    from app.models.change import ChangeConcern
    async with session_factory() as s:
        c = ChangeConcern(change_id=change_id, kind=kind, note=note,
                          raised_by=raised_by, department_id=department_id)
        s.add(c)
        await s.commit()
        return c.id


async def make_department_member(session_factory, user_id: int, name: str) -> int:
    """Get-or-create the department by name and add the user to it."""
    from sqlalchemy import select as _select
    from app.models.workflow import Department, UserDepartment
    async with session_factory() as s:
        dept = (await s.execute(_select(Department).where(Department.name == name))).scalar_one_or_none()
        if dept is None:
            dept = Department(name=name, flow_type="action", is_active=True)
            s.add(dept)
            await s.flush()
        if await s.get(UserDepartment, (user_id, dept.id)) is None:
            s.add(UserDepartment(user_id=user_id, department_id=dept.id))
        await s.commit()
        return dept.id


async def make_tool_engineer(session_factory, user_id: int) -> int:
    """Tool data (tool fields, produces links, shrinkage, DFM) is Tool Engineer or admin only
    (app/services/tool_rights.py); the seeded engineer is no admin."""
    return await make_department_member(session_factory, user_id, "Tool Engineer")


@pytest_asyncio.fixture
async def tool_engineer(session_factory, seed):
    """The seeded engineer as a Tool Engineer member (use with autouse in tool-data test modules)."""
    return await make_tool_engineer(session_factory, seed["engineer_id"])


@pytest_asyncio.fixture
async def item_editor(session_factory, seed):
    """The seeded engineer may create and change tools, gauges and assembly equipment
    (Tool Engineer, APQP, Manufacturing Engineer: app/services/tool_rights.py and
    equipment_rights.py). For tests that only need such an item to exist."""
    for name in ("Tool Engineer", "APQP", "Manufacturing Engineer"):
        await make_department_member(session_factory, seed["engineer_id"], name)


async def make_development_member(session_factory, user_id: int) -> int:
    """Impact confirmation is Development-only (no admin shortcut), so any
    test confirming through the API needs the confirming user in Development.
    Get-or-create: several modules build the department themselves and the
    name-based authz lookup must stay unambiguous."""
    from sqlalchemy import select as _select
    from app.models.workflow import Department, UserDepartment
    async with session_factory() as s:
        dept = (await s.execute(_select(Department).where(
            Department.name == "Development"))).scalar_one_or_none()
        if dept is None:
            dept = Department(name="Development", flow_type="action", is_active=True)
            s.add(dept)
            await s.flush()
        if await s.get(UserDepartment, (user_id, dept.id)) is None:
            s.add(UserDepartment(user_id=user_id, department_id=dept.id))
        await s.commit()
        return dept.id


async def lock_impact(session_factory, change_id: int, actor_id: int = 1):
    """Stamp the impacted-set lock directly (bypasses confirm authz) so
    state-machine tests can cross the -> in_assessment hard gate."""
    from datetime import datetime
    from app.models.change import ChangeRequest
    async with session_factory() as s:
        change = await s.get(ChangeRequest, change_id)
        change.impact_confirmed_by = actor_id
        change.impact_confirmed_at = datetime.utcnow()
        await s.commit()


async def finalize_costing(session_factory, change_id: int, actor_id: int = 1):
    """Stamp every assessment's costing finalized directly (bypasses the
    lines/positions finalize asks for) so state-machine tests can close
    costing past the C5 guard (ECR-solid: every owing department finalized).
    Same shortcut as lock_impact; the real flow is in test_early_costing.py."""
    import json as _json
    from datetime import datetime, timedelta
    from sqlalchemy import select as _select
    from app.models.change import ChangeAssessment
    at = (datetime.utcnow() + timedelta(seconds=1)).isoformat()
    async with session_factory() as s:
        for a in (await s.execute(_select(ChangeAssessment).where(
                ChangeAssessment.change_id == change_id))).scalars():
            d = _json.loads(a.details) if a.details else {}
            d.update(costing_finalized_at=at, costing_finalized_by=actor_id)
            a.details = _json.dumps(d)
        await s.commit()


async def ready_to_finalize(session_factory, change_id: int, department_id: int,
                            actor_id: int = 1, *, support_hours: float = 0.0,
                            book_hours: bool = True, transport: bool = True,
                            time_critical: bool | None = True,
                            assessment_hours: bool = True):
    """Make a department pass the 2026-11-08/09 finalize rules a test is not
    about, straight in the DB (same shortcut as lock_impact): an
    implementation support / 'PM time still to come' line with hours
    (support_hours, 0 allowed) unless one exists, a costing booking after its
    assessment (book_hours; counts in assessment/costing for the PM),
    transport 0 on every quote without it (transport) and an answer on every
    unanswered spare part (time_critical; None leaves them). The rules
    themselves are tested on purpose in test_early_costing.py,
    test_auto_advance.py and test_costing_positions.py."""
    from datetime import datetime, timedelta
    from sqlalchemy import select as _select
    from app.models.change import ChangeAssessment, ChangeRequest
    from app.models.change_cost import CostingOffer, CostingPosition
    from app.models.change_impl import ImplementationBooking
    async with session_factory() as s:
        change = await s.get(ChangeRequest, change_id)
        positions = (await s.execute(_select(CostingPosition).where(
            CostingPosition.change_id == change_id,
            CostingPosition.department_id == department_id))).scalars().all()
        if support_hours is not None and not any(
                p.kind == "support_effort" and p.hours is not None for p in positions):
            s.add(CostingPosition(
                change_id=change_id, department_id=department_id,
                kind="support_effort", label="Implementation support (h)",
                hours=support_hours, created_by=actor_id))
        if transport:
            for p in positions:
                for o in (await s.execute(_select(CostingOffer).where(
                        CostingOffer.position_id == p.id))).scalars():
                    if o.shipping_cost is None:
                        o.shipping_cost = 0.0
        if time_critical is not None:
            for p in positions:
                if p.is_spare_part and p.time_critical is None:
                    p.time_critical = time_critical
        if book_hours:
            since = max((a.submitted_at for a in (await s.execute(
                _select(ChangeAssessment).where(
                    ChangeAssessment.change_id == change_id,
                    ChangeAssessment.department_id == department_id))).scalars()
                if a.submitted_at), default=None)
            at = max(datetime.utcnow(), since or datetime.utcnow()) + timedelta(seconds=1)
            s.add(ImplementationBooking(
                change_id=change_id, department_id=department_id, hours=0.5,
                booked_by=actor_id, booked_at=at, work_date=at.date(),
                status_at_booking=change.status, note="costing (test)"))
        if assessment_hours:
            # the Assessment effort row is required too (Christoph 2026-11-09)
            now = datetime.utcnow()
            s.add(ImplementationBooking(
                change_id=change_id, department_id=department_id, hours=0.5,
                booked_by=actor_id, booked_at=now, work_date=now.date(),
                status_at_booking=change.status, activity="assessment",
                note="assessment (test)"))
        await s.commit()


async def validate_timing(session_factory, change_id: int, actor_id: int = 1):
    """Stamp 'Timing validated' directly (bypasses the detailed plan and the
    teams' confirmations) so state-machine tests can cross the approved ->
    in_implementation soft guard. Same shortcut as lock_impact; the real
    flow is covered in test_change_plan.py."""
    from datetime import datetime
    from app.models.change import ChangeRequest
    async with session_factory() as s:
        change = await s.get(ChangeRequest, change_id)
        change.timing_validated_by = actor_id
        change.timing_validated_at = datetime.utcnow()
        await s.commit()


async def complete_release_step(session_factory, change_id: int,
                                actor_id: int = 1):
    """Answer every release-checklist item 'done' and complete the lessons
    step directly, so state-machine tests can cross the in_validation ->
    released soft guard. The real flow is covered in
    test_release_checklist.py."""
    from datetime import datetime
    from sqlalchemy import select as _select
    from app.models.change import ChangeRequest
    from app.models.change_validation import ChangeReleaseCheck
    from app.services.release_checklist import CHECK_KEYS
    async with session_factory() as s:
        have = {r.check_key: r for r in (await s.execute(_select(
            ChangeReleaseCheck).where(
                ChangeReleaseCheck.change_id == change_id))).scalars()}
        for key in CHECK_KEYS:
            row = have.get(key) or ChangeReleaseCheck(
                change_id=change_id, check_key=key)
            row.status = "done"
            row.checked_by = actor_id
            row.checked_at = datetime.utcnow()
            s.add(row)
        change = await s.get(ChangeRequest, change_id)
        change.lessons_done_by = actor_id
        change.lessons_done_at = datetime.utcnow()
        change.lessons_none_reason = "test fixture"
        await s.commit()


async def make_internal(client, auth, change_id: int):
    """Turn a freshly captured change internal.

    Creating one outright is refused while the system runs the external flow
    only (POST /changes), but the internal path itself is real, tested
    functionality — and PATCH still allows the flip during capture/scoping.
    Tests that exercise the internal flow go through here."""
    res = await client.patch(f"/api/v1/changes/{change_id}",
                             json={"customer_relevant": False}, headers=auth)
    assert res.status_code == 200, res.text
    assert res.json()["customer_relevant"] is False
    return res.json()


async def satisfy_capture_gate(client, auth, change_id: int, *,
                               answer_ppap: bool = True):
    """Kickoff (captured -> scoping) is soft-gated on a complete capture:
    a description, at least one attachment, and — for customer-relevant
    changes — the quote deadline, plus a change lead (spec §16). See
    ChangeService._guard. The date is set unconditionally here; it is
    harmless on internal changes. A change with no lead gets its raiser.

    HARD #7 (SCOPING_V2): an internal change proceeds only once Quality
    answered the ppap_decision. Tests about other rules get Quality's 'no'
    recorded here (ignored on a customer change); the gate itself is
    covered by test_ecr_solid_ppap_flip.py, which passes answer_ppap=False."""
    if answer_ppap:
        await record_ppap_no(client, change_id)
    cur = await client.get(f"/api/v1/changes/{change_id}", headers=auth)
    if cur.status_code == 200 and cur.json().get("lead_id") is None:
        # Assigning the lead is PM's (or the admin's) act, not the
        # capturer's: done as the admin.
        res = await client.patch(f"/api/v1/changes/{change_id}",
                                 json={"lead_id": cur.json()["raised_by"]},
                                 headers=_mint_cookie("admin@test.io"))
        assert res.status_code == 200, res.text
    res = await client.patch(
        f"/api/v1/changes/{change_id}",
        json={"description": "Captured by Sales",
              "required_by_date": "2026-12-31T12:00:00Z",
              # §2 (SCOPING_V2): an internal change says what is wrong today
              # and the target (ignored by the kickoff of a customer change)
              "problem_value": 12.4, "problem_unit": "g", "target_value": 12.0},
        headers=auth)
    assert res.status_code == 200, res.text
    # §2: the customer's own file (typed); it is an attachment for any change
    res = await client.post(
        f"/api/v1/changes/{change_id}/attachments",
        files={"file": ("capture.txt", b"capture evidence", "text/plain")},
        data={"kind": "customer_file"}, headers=auth)
    assert res.status_code in (200, 201), res.text
    # 2026-10-27: no proceed out of scoping without the PM's scope (as admin)
    res = await client.put(f"/api/v1/changes/{change_id}/scope-definition",
                           json={"scope_definition": "Scope: the captured parts"},
                           headers=_mint_cookie("admin@test.io"))
    assert res.status_code == 200, res.text


async def record_ppap_no(client, change_id: int):
    """Quality's ppap_decision 'no' (HARD #7), written directly."""
    from datetime import datetime
    from sqlalchemy import update
    from app.models.change import ChangeRequest
    async with client.session_factory() as s:
        await s.execute(update(ChangeRequest).where(
            ChangeRequest.id == change_id).values(
            ppap_decision="no", ppap_basis="control_plan",
            ppap_ref="CP-TEST rev 1", ppap_decided_at=datetime.utcnow()))
        await s.commit()


async def to_scoping(client, auth, change_id: int):
    """Complete the capture and kick the change off into scoping — where
    meetings and the impacted-set lock live."""
    await satisfy_capture_gate(client, auth, change_id)
    res = await client.post(f"/api/v1/changes/{change_id}/transition",
                            json={"to_status": "scoping"}, headers=auth)
    assert res.status_code == 200, res.text
    return res


async def advance_to_assessment(client, auth, session_factory, change_id: int,
                                dept_ids: list[int] | None = None):
    """captured -> scoping -> (deadline + proceed meeting) -> in_assessment."""
    await satisfy_capture_gate(client, auth, change_id)
    res = await client.post(f"/api/v1/changes/{change_id}/transition",
                            json={"to_status": "scoping"}, headers=auth)
    assert res.status_code == 200, res.text
    # A required-by deadline is a scoping-exit gate (see ChangeService._guard).
    res = await client.patch(f"/api/v1/changes/{change_id}",
                             json={"required_by_date": "2026-12-31T12:00:00Z"}, headers=auth)
    assert res.status_code == 200, res.text
    await record_proceed_meeting(session_factory, change_id, dept_ids)
    await lock_impact(session_factory, change_id)  # cross the -> in_assessment hard gate
    res = await client.post(f"/api/v1/changes/{change_id}/transition",
                            json={"to_status": "in_assessment"}, headers=auth)
    assert res.status_code == 200, res.text


async def approve_gates(client, auth, change_id: int, *keys):
    """Set the given change gates to 'yes' (all three when no keys given)."""
    for k in keys or ("feasibility", "budget", "release"):
        res = await client.put(
            f"/api/v1/changes/{change_id}/gates/{k}",
            json={"decision": "yes"}, headers=auth,
        )
        assert res.status_code == 200, res.text


@pytest_asyncio.fixture
async def admin_auth(client):
    return await login(client, "admin@test.io", ADMIN_PASSWORD)


@pytest_asyncio.fixture
async def eng_auth(client):
    return await login(client, "eng@test.io", ENGINEER_PASSWORD)


@pytest_asyncio.fixture
async def seed_forms(session_factory, seed):
    """Load the JSON form definitions into the test DB."""
    from app.forms.loader import load_definitions
    async with session_factory() as s:
        await load_definitions(s)
        await s.commit()


@pytest_asyncio.fixture
async def part(client, eng_auth, seed):
    """A part with one customer review revision E1; returns {'part_id', 'revision_id'}."""
    res = await client.post(
        "/api/v1/parts",
        json={
            "project_id": seed["project_id"],
            "part_number": "P-100",
            "name": "Housing",
            "part_type": "sub_assembly",
            "data_classification": "confidential",
        },
        headers=eng_auth,
    )
    assert res.status_code in (200, 201), res.text
    part_id = res.json()["id"]

    res = await receive_active(
        client, part_id, eng_auth,
        statement="review", received_at="2026-09-01", summary="initial")
    assert res.status_code == 201, res.text
    return {"part_id": part_id, "revision_id": res.json()["id"]}


async def freeze_revision(session_factory, revision_id: int):
    """Force a revision into frozen state directly in the DB."""
    from app.models.part import PartRevision
    from sqlalchemy import update

    async with session_factory() as s:
        await s.execute(
            update(PartRevision).where(PartRevision.id == revision_id).values(status="frozen")
        )
        await s.commit()


@pytest_asyncio.fixture
async def check_wf_standards(session_factory, seed):
    """Seed the ECN Implementation check-workflow templates + category mappings."""
    from app.services.wf_seed_service import seed_check_standards
    async with session_factory() as s:
        await seed_check_standards(s)
        await s.commit()


async def force_complete_check_workflows(session_factory, change_id: int):
    """Mark every check-WF instance of a change's ECN revisions completed —
    for tests that need to pass the ready-to-go guard without driving tasks."""
    from datetime import datetime
    from sqlalchemy import select, update
    from app.models.change import ChangeImpactedItem
    from app.models.workflow import WfInstance
    async with session_factory() as s:
        rev_ids = [r for (r,) in await s.execute(
            select(ChangeImpactedItem.resulting_revision_id).where(
                ChangeImpactedItem.change_id == change_id,
                ChangeImpactedItem.resulting_revision_id.is_not(None)))]
        if rev_ids:
            await s.execute(update(WfInstance)
                            .where(WfInstance.part_revision_id.in_(rev_ids))
                            .values(status="completed",
                                    completed_at=datetime.utcnow()))
        await s.commit()



async def complete_tool_changes(session_factory, change_id: int):
    """C21: the 'Implement tool change' step of each active check workflow is
    done (its tasks approved, its stage reached), the instance stays active:
    for tests that pass into validation (SOFT tool_change_open) but still
    need the ready-to-go guard on release."""
    from datetime import datetime
    from sqlalchemy import select, update
    from app.models.change import ChangeImpactedItem
    from app.models.workflow import WfInstance, WfInstanceTask, WfStage, WfStep
    from app.services.wf_seed_service import TOOL_CHANGE_STEP
    async with session_factory() as s:
        rev_ids = [r for (r,) in await s.execute(
            select(ChangeImpactedItem.resulting_revision_id).where(
                ChangeImpactedItem.change_id == change_id,
                ChangeImpactedItem.resulting_revision_id.is_not(None)))]
        rows = (await s.execute(
            select(WfInstance, WfStage.stage_order, WfStep.id)
            .join(WfStage, WfStage.template_id == WfInstance.template_id)
            .join(WfStep, WfStep.stage_id == WfStage.id)
            .where(WfInstance.part_revision_id.in_(rev_ids),
                   WfInstance.status == "active",
                   WfStep.step_name == TOOL_CHANGE_STEP))).all() if rev_ids else []
        for inst, order, step_id in rows:
            inst.current_stage_order = max(inst.current_stage_order or 0, order)
            await s.execute(update(WfInstanceTask)
                            .where(WfInstanceTask.instance_id == inst.id,
                                   WfInstanceTask.step_id == step_id)
                            .values(status="approved",
                                    completed_at=datetime.utcnow()))
        await s.commit()

MATERIALDB_ITEMS = [
    {"id": 11, "ktx_number": "40-1234", "trade_name": "Ultramid B3WG6", "grade": "black 00564",
     "manufacturer": "BASF", "family": "PA6", "classification": "series", "iso_designation": "PA6-GF30",
     "supplier": None},
    {"id": 12, "ktx_number": None, "trade_name": "REZYcom PA6 RB122 F15", "grade": None,
     "manufacturer": "Polykemi", "family": "PA6", "classification": "research", "iso_designation": "PA6-GF15",
     "supplier": None},
    {"id": 13, "ktx_number": "40-2002", "trade_name": "Hostacom TRC 787N", "grade": None,
     "manufacturer": "LyondellBasell", "family": "PP", "classification": "series", "iso_designation": "PP-TD20",
     "supplier": None},
]


@pytest_asyncio.fixture
async def materialdb(monkeypatch):
    """MaterialDB configured and answered by an in-process mock. Mutate
    state["items"] to change what MaterialDB returns, set state["fail"] to
    "down" (connection error) or "500" (error answer)."""
    import copy
    import httpx
    from app.services import materialdb_client

    settings = get_settings()
    monkeypatch.setattr(settings, "materialdb_base_url", "http://materialdb.test/")
    monkeypatch.setattr(settings, "materialdb_service_token", "svc-token")
    state = {"items": copy.deepcopy(MATERIALDB_ITEMS), "fail": None, "calls": 0, "auth": None, "url": None}

    def handler(request: httpx.Request) -> httpx.Response:
        state["calls"] += 1
        state["auth"] = request.headers.get("authorization")
        state["url"] = str(request.url)
        if state["fail"] == "down":
            raise httpx.ConnectError("connection refused", request=request)
        if state["fail"] == "500":
            return httpx.Response(500, json={"detail": "boom"})
        return httpx.Response(200, json=state["items"])

    monkeypatch.setattr(materialdb_client, "TRANSPORT", httpx.MockTransport(handler))
    materialdb_client.clear_cache()
    yield state
    materialdb_client.clear_cache()


@pytest_asyncio.fixture
async def impact_confirm_on(monkeypatch):
    """Switch Development's manual impact confirm back on
    (cm_switches.IMPACT_CONFIRM_STEP_ENABLED, off since 2026-10-14) for the
    tests that cover the parked step."""
    from app.services import cm_switches
    monkeypatch.setattr(cm_switches, "IMPACT_CONFIRM_STEP_ENABLED", True)


# C33 (SCOPING_V2): a new scoping question names its type, who answers and
# what the answer changes in the scope; tests that raise one spread this.
QUESTION = {"flag_type": "question", "check_what": "other",
            "answer_from": "our_team", "scope_effect": "Decides which parts are in scope"}


@pytest.fixture
def old_question_routing(monkeypatch):
    """C8 routing (Sales / the lead get an assessment question) as it was
    before Christoph's 2026-11-08 'the asker owns the question'."""
    from app.services import cm_switches
    monkeypatch.setattr(cm_switches, "ASKER_OWNS_QUESTION", False)


@pytest.fixture(autouse=True)
def _hours_optional_by_default(monkeypatch, request):
    """Older tests submit without hours; the rule (Christoph 2026-11-08) is
    tested on purpose with the marker hours_required."""
    if request.node.get_closest_marker("hours_required") is None:
        from app.services import cm_switches
        monkeypatch.setattr(cm_switches, "ASSESSMENT_HOURS_REQUIRED", False)


@pytest.fixture(autouse=True)
def _manual_close_by_default(monkeypatch, request):
    """Older tests close assessment and costing by hand; the automatic move
    (Christoph 2026-11-09, services/auto_advance) is tested on purpose with
    the marker auto_advance."""
    if request.node.get_closest_marker("auto_advance") is None:
        from app.services import auto_advance
        monkeypatch.setattr(auto_advance, "ON", False)


# ---- Project LOP fixtures (tests/test_lop_*.py) ----------------------------

async def _lop_user(session_factory, org_id: int, name: str) -> int:
    from app.auth.security import get_password_hash as _hash
    async with session_factory() as s:
        u = User(organization_id=org_id, username=name, email=f"{name}@test.io",
                 full_name=name.title(), hashed_password=_hash(f"{name}-secret-1"),
                 role="engineer", is_active=True, mfa_enabled=False)
        s.add(u)
        await s.commit()
        return u.id


@pytest_asyncio.fixture
async def lop_project(client, session_factory, seed, admin_auth):
    """A LOP-enabled project. Team: the seeded engineer is the Project Manager,
    `quality` the APQP responsible, `sales` the Sales responsible. Logistics
    exists as a department but has nobody on the team. `outsider` is an active
    user who is not in the team."""
    from types import SimpleNamespace
    from sqlalchemy import select
    async with session_factory() as s:
        plant_id = (await s.execute(select(Plant.id))).scalars().first()
        p = Project(plant_id=plant_id, name="LOP Project", code="lop1",
                    status="active", lop_enabled=True)
        s.add(p)
        await s.commit()
        project_id = p.id
    quality = await _lop_user(session_factory, seed["org_id"], "quality")
    sales = await _lop_user(session_factory, seed["org_id"], "sales")
    outsider = await _lop_user(session_factory, seed["org_id"], "outsider")
    pm_dept = await make_department_member(session_factory, seed["engineer_id"], "Project Manager")
    apqp = await make_department_member(session_factory, quality, "APQP")
    sales_dept = await make_department_member(session_factory, sales, "Sales")
    logistics = await make_department_member(session_factory, outsider, "Logistics")
    # the outsider sits in Logistics but is never put on the team
    for dept, uid in ((pm_dept, seed["engineer_id"]), (apqp, quality), (sales_dept, sales)):
        r = await client.put(f"/api/v1/projects/{project_id}/team", headers=admin_auth,
                             json={"department_id": dept, "user_id": uid})
        assert r.status_code == 200, r.text
    return SimpleNamespace(
        id=project_id, code="lop1", pm_id=seed["engineer_id"], pm_dept_id=pm_dept,
        apqp_id=apqp, quality_user_id=quality, sales_dept_id=sales_dept,
        sales_user_id=sales, logistics_id=logistics, outsider_id=outsider)


@pytest_asyncio.fixture
async def plain_project(session_factory, seed):
    """A project that has not switched LOP on."""
    from types import SimpleNamespace
    return SimpleNamespace(id=seed["project_id"])


@pytest_asyncio.fixture
async def pm_auth(client, lop_project):
    return await login(client, "eng@test.io")


@pytest_asyncio.fixture
async def quality_auth(client, lop_project):
    return await login(client, "quality@test.io")


@pytest_asyncio.fixture
async def sales_auth(client, lop_project):
    return await login(client, "sales@test.io")


@pytest_asyncio.fixture
async def outsider_auth(client, lop_project):
    return await login(client, "outsider@test.io")


@pytest_asyncio.fixture
async def line(client, lop_project, pm_auth):
    """A PM task for the APQP department, due 2026-11-20 (responsible: quality)."""
    r = await client.post(f"/api/v1/lop/projects/{lop_project.id}/lines", headers=pm_auth,
                          json={"title": "Gauge concept", "department_id": lop_project.apqp_id,
                                "due_date": "2026-11-20"})
    assert r.status_code == 201, r.text
    return r.json()["id"]
