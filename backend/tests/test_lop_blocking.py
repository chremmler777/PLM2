"""Project LOP: blocking / not blocking / template placeholders, and the
tool status view (Christoph 2026-12-14, for Wolfgang and Matthias on 1748)."""
import httpx
import pytest
from sqlalchemy import select

from app.core.config import get_settings
from app.models.entities import Project
from app.models.lop import LopEvent
from app.models.part import Part
from app.services import pdb_client
from app.services.lop_service import pdb_topic_flags
from app.services.lop_tool_status import LEGEND, STAGES, stage_of, tool_rows



BASE = "/api/v1/lop"


def topic(i, tool="3345", age=10, **kw):
    t = {"id": i, "tool_number": tool, "issue": f"Issue {i}", "todo": f"Fix {i}",
         "department": "Process ENG", "date_recorded": "2026-10-01", "age_days": age,
         "last_log_at": None, "escalation_level": 0, "escalated": False,
         "committed_until": None, "handover_impact": None}
    t.update(kw)
    return t


TOOLS = [
    {"tool_number": "3345", "tool_name": "UBV Mitte", "ps": "B", "ts": "B", "open_topics": 9,
     "next_sampling": {"start_date": "2026-12-18", "machine": "KM 1600-1", "state": "confirmed"},
     "sampling_requested_week": None},
    {"tool_number": "3346", "tool_name": "UBV Links", "ps": "A", "ts": "A", "open_topics": 0,
     "next_sampling": None, "sampling_requested_week": None},
    {"tool_number": "3347", "tool_name": "UBV Rechts", "ps": "C", "ts": "C", "open_topics": 6,
     "next_sampling": None, "sampling_requested_week": None},
]


class Pdb:
    def __init__(self):
        self.topics = []
        self.fail = None

    def handler(self, request: httpx.Request) -> httpx.Response:
        if self.fail:
            return httpx.Response(self.fail)
        if request.url.path.endswith("/status"):
            return httpx.Response(200, json={"tool_count": len(TOOLS), "funnel": {}, "tools": TOOLS})
        return httpx.Response(200, json=self.topics)


@pytest.fixture
def pdb(monkeypatch):
    fake = Pdb()
    monkeypatch.setattr(get_settings(), "pdb_service_token", "tok")
    monkeypatch.setattr(pdb_client, "default_transport", httpx.MockTransport(fake.handler))
    pdb_client.clear_cache()
    yield fake
    pdb_client.clear_cache()


@pytest.fixture
async def pdb_project(lop_project, session_factory):
    async with session_factory() as s:
        (await s.get(Project, lop_project.id)).code = "1748"
        await s.commit()
    return lop_project


@pytest.fixture
async def tool_3345(session_factory, lop_project, seed):
    async with session_factory() as s:
        p = Part(project_id=lop_project.id, part_number="3345", name="UBV Mitte",
                 part_type="internal_mfg", created_by=seed["admin_id"], item_category="tool")
        s.add(p)
        await s.commit()
        return p.id


# ------------------------------------------------------------ the flags
def test_flags_from_the_new_pdb_feed():
    assert pdb_topic_flags({"placeholder": True, "blocking": False}) == (True, False)
    assert pdb_topic_flags({"placeholder": False, "blocking": True}) == (False, True)
    assert pdb_topic_flags({"placeholder": False, "blocking": False}) == (False, False)
    # a placeholder never blocks, whatever else PDB says
    assert pdb_topic_flags({"placeholder": True, "blocking": True}) == (True, False)


def test_flags_fall_back_when_pdb_has_no_new_fields():
    assert pdb_topic_flags({"handover_impact": None, "committed_until": None}) == (False, True)
    assert pdb_topic_flags({"handover_impact": "fundamental"}) == (False, True)
    assert pdb_topic_flags({"handover_impact": "committed", "committed_until": None}) == (False, False)
    assert pdb_topic_flags({"handover_impact": None, "committed_until": "2027-01-10"}) == (False, False)
    assert pdb_topic_flags({"handover_impact": False}) == (False, True)      # very old PDB: a bool


# --------------------------------------------------------- the /pdb route
async def test_pdb_route_counts_and_keeps_placeholders_out_of_the_default_list(
        client, pm_auth, pdb_project, pdb):
    pdb.topics = (
        [topic(i, issue=f"Sampling issue {i}", placeholder=True, blocking=False, age=90) for i in range(1, 7)]
        + [topic(10, escalated=True, escalation_level=2, placeholder=True, blocking=False)]
        + [topic(20 + i, age=i, committed_until="2027-01-15") for i in range(12)]   # not blocking
        + [topic(40 + i, age=1) for i in range(13)]                                   # blocking
    )
    b = (await client.get(f"{BASE}/projects/{pdb_project.id}/pdb", headers=pm_auth)).json()
    assert b["counts"] == {"blocking": 13, "not_blocking": 12, "placeholder": 7, "escalated_blocking": 0}
    keys = {t["ref_key"] for t in b["topics"]}
    # every blocking topic, the escalated placeholder, the ten oldest not blocking
    assert {str(40 + i) for i in range(13)} <= keys and "10" in keys
    assert not keys & {str(i) for i in range(1, 7)}
    assert len(keys & {str(20 + i) for i in range(12)}) == 10 and b["hidden"] == 2
    one = next(t for t in b["topics"] if t["ref_key"] == "40")
    assert one["blocking"] is True and one["placeholder"] is False
    ph = next(t for t in b["topics"] if t["ref_key"] == "10")
    assert ph["blocking"] is False and ph["placeholder"] is True
    full = (await client.get(f"{BASE}/projects/{pdb_project.id}/pdb?all=true", headers=pm_auth)).json()
    assert len(full["topics"]) == 32 and full["hidden"] == 0


async def test_pinned_topic_shows_pdb_flag_and_cannot_be_switched_in_the_lop(
        client, pm_auth, pdb_project, pdb):
    pdb.topics = [topic(7, committed_until="2027-01-10")]
    r = await client.post(f"{BASE}/projects/{pdb_project.id}/pdb/7/pin", headers=pm_auth,
                          json={"responsible_id": pdb_project.pm_id, "due_date": "2027-01-10"})
    assert r.status_code == 201, r.text
    assert r.json()["blocking"] is False
    r2 = await client.patch(f"{BASE}/lines/{r.json()['id']}", headers=pm_auth, json={"blocking": True})
    assert r2.status_code == 400 and "PDB" in r2.text


# ---------------------------------------------------- blocking on LOP lines
async def test_new_line_is_not_blocking_and_the_pm_switches_it(
        client, pm_auth, quality_auth, lop_project, session_factory):
    r = await client.post(f"{BASE}/projects/{lop_project.id}/lines", headers=pm_auth,
                          json={"title": "Warm measurement", "department_id": lop_project.apqp_id,
                                "due_date": "2027-01-20"})
    assert r.status_code == 201, r.text
    line = r.json()
    assert line["blocking"] is False
    # the responsible (not the PM) may not switch it
    no = await client.patch(f"{BASE}/lines/{line['id']}", headers=quality_auth, json={"blocking": True})
    assert no.status_code == 403
    yes = await client.patch(f"{BASE}/lines/{line['id']}", headers=pm_auth, json={"blocking": True})
    assert yes.status_code == 200 and yes.json()["blocking"] is True
    async with session_factory() as s:
        ev = (await s.execute(select(LopEvent).where(
            LopEvent.line_id == line["id"], LopEvent.field == "blocking"))).scalars().all()
    assert [(e.old_value, e.new_value) for e in ev] == [("no", "yes")]
    created = await client.post(f"{BASE}/projects/{lop_project.id}/lines", headers=pm_auth,
                                json={"title": "Gauge", "blocking": True})
    assert created.json()["blocking"] is True
    listed = (await client.get(f"{BASE}/projects/{lop_project.id}?view=open", headers=pm_auth)).json()
    assert {ln["title"]: ln["blocking"] for ln in listed["lines"]} == {
        "Warm measurement": True, "Gauge": True}


# ---------------------------------------------------------- tool status
def test_every_letter_pair_has_a_stage():
    assert stage_of("C", "C") == stage_of("C", None) == stage_of("C", "A") == "optimization"
    assert stage_of("B", "C") == stage_of("B", None) == "qualifying"
    assert stage_of("B", "B") == "technical_ready"
    assert stage_of("B", "A") == "technical_done"
    assert stage_of("A", "A") == "full_handover"
    assert stage_of("A", "B") == stage_of("A", "C") == stage_of("a", None) == "series_tool_open"
    assert stage_of(None, None) == stage_of("", " ") == "not_started"
    assert stage_of(None, "B") == "incomplete" and stage_of("X", "A") == "incomplete"
    assert set(STAGES) == {s["stage"] for s in LEGEND["stages"]}


def test_german_texts_have_no_umlauts():
    texts = [s["de"] for s in LEGEND["stages"]] + LEGEND["notes"]["de"]
    assert not any(ch in t for t in texts for ch in "äöüÄÖÜß")


def test_tool_rows_count_blocking_only_and_name_the_next_point():
    topics = [topic(1, issue="Sampling issue 1", placeholder=True, blocking=False),
              topic(2, issue="Flash at parting line", age=40),
              topic(3, issue="Sink mark", age=60),
              topic(4, issue="Warp", age=5, escalated=True),
              topic(5, issue="Cpk", committed_until="2027-01-10"),
              topic(6, tool="3347", issue="Short shot")]
    lines = [{"id": 9, "status": "open", "blocking": True, "title": "Gauge for trial",
              "text": "Gauge for trial", "department_name": "APQP", "due_date": "2026-12-20",
              "late": False, "equipment": [{"tool_number": "3345"}]},
             {"id": 10, "status": "open", "blocking": False, "title": "Info",
              "text": "Info", "equipment": [{"tool_number": "3345"}]}]
    rows = {r["tool_number"]: r for r in tool_rows({"tools": TOOLS}, topics, lines)}
    r = rows["3345"]
    assert (r["blocking"], r["not_blocking"], r["placeholder"], r["escalated_blocking"]) == (4, 1, 1, 1)
    assert r["next_blocking"]["title"] == "Warp" and r["next_blocking"]["source"] == "pdb"
    assert r["stage"] == "technical_ready" and r["meaning"]["de"].startswith("Technische Uebergabe kann starten")
    assert r["next_sampling"]["start_date"] == "2026-12-18"
    assert rows["3346"]["blocking"] == 0 and rows["3346"]["next_blocking"] is None
    assert rows["3346"]["stage"] == "full_handover"
    assert rows["3347"]["blocking"] == 1 and rows["3347"]["stage"] == "optimization"


async def test_tool_status_route_for_any_reader(
        client, pm_auth, outsider_auth, pdb_project, pdb, tool_3345):
    pdb.topics = [topic(1, placeholder=True, blocking=False), topic(2, issue="Flash")]
    r = await client.post(f"{BASE}/projects/{pdb_project.id}/lines", headers=pm_auth,
                          json={"title": "Gauge for trial", "blocking": True,
                                "equipment_ids": [tool_3345]})
    assert r.status_code == 201, r.text
    b = await client.get(f"{BASE}/projects/{pdb_project.id}/tool-status", headers=outsider_auth)
    assert b.status_code == 200, b.text
    body = b.json()
    assert body["available"] is True and body["project"]["code"] == "1748"
    assert [t["tool_number"] for t in body["tools"]] == ["3345", "3346", "3347"]
    t = body["tools"][0]
    assert t["blocking"] == 2 and t["placeholder"] == 1 and t["ps"] == "B" and t["ts"] == "B"
    assert body["legend"]["stages"][0]["stage"] == "optimization"


async def test_tool_status_says_when_pdb_is_down(client, pm_auth, pdb_project, pdb):
    pdb.fail = 503
    body = (await client.get(f"{BASE}/projects/{pdb_project.id}/tool-status", headers=pm_auth)).json()
    assert body["available"] is False and body["tools"] == [] and body["reason"]
