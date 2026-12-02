import json
from pathlib import Path

from sqlalchemy import select

from app.forms.compute import recompute
from app.forms.validate import validate_definition, missing_for_submit
from app.forms.loader import load_definitions, DEFINITIONS_DIR, latest_definitions
from app.models.forms import FormDefinition

TEMPLATE = json.loads((Path(__file__).resolve().parents[1] / "app" / "data" / "sep_template.json").read_text())

MINI = {
    "key": "mini", "version": 1, "title": "Mini", "implements": None, "cardinality": "single",
    "gate_items": False, "sep_items": ["K0/RG1:2"], "signatures": [], "required_for_submit": ["header.name", "rows"],
    "sections": [
        {"id": "header", "title": "H", "kind": "fields", "fields": [
            {"id": "name", "label": "Name", "type": "text", "prefill": "project.name"},
            {"id": "n", "label": "N", "type": "number"},
            {"id": "double", "label": "Double", "type": "computed", "expr": "n * 2"},
        ]},
        {"id": "rows", "title": "Rows", "kind": "table", "min_rows": 1, "columns": [
            {"id": "q", "label": "Q", "type": "number"},
            {"id": "p", "label": "P", "type": "number"},
            {"id": "r", "label": "R", "type": "computed", "expr": "q * p"},
            {"id": "status", "label": "Status", "type": "choice", "options": ["open", "done"]},
        ], "footer": [{"label": "Open", "expr": "count(status == 'open')"}]},
    ],
}


def test_recompute_fields_tables_footer():
    data = {"header": {"name": "x", "n": 2}, "rows": [{"q": 0.5, "p": 1, "status": "open"}, {"q": 1, "p": 1, "status": "done"}]}
    out = recompute(MINI, data)
    assert out["header"]["double"] == 4
    assert [r["r"] for r in out["rows"]] == [0.5, 1]
    assert out["rows_footer"] == {"Open": 1}


def test_validate_definition_catches_problems():
    assert validate_definition(MINI, TEMPLATE) == []
    bad = json.loads(json.dumps(MINI))
    bad["sep_items"] = ["K0/RG1:999"]
    bad["sections"][0]["fields"][0]["prefill"] = "rfq.sop"
    bad["sections"][0]["fields"][1]["type"] = "money"
    bad["sections"][0]["fields"][2]["expr"] = "nope * 2"
    problems = validate_definition(bad, TEMPLATE)
    assert any("K0/RG1:999" in p for p in problems)
    assert any("rfq.sop" in p for p in problems)
    assert any("money" in p for p in problems)
    assert any("nope" in p for p in problems)


def test_missing_for_submit():
    assert missing_for_submit(MINI, {"header": {"name": ""}, "rows": []}) == ["header.name", "rows"]
    assert missing_for_submit(MINI, {"header": {"name": "a"}, "rows": [{"q": 1}]}) == []


def test_all_shipped_definitions_valid():
    files = sorted(DEFINITIONS_DIR.glob("*.json"))
    keys = [f.stem for f in files if f.stem != "expr_vectors"]
    assert set(keys) >= {"risk_assessment", "sales_pm_handover", "project_legitimization",
                         "contact_list", "lop", "deviation_agreement", "feasibility_agreement"}
    for f in files:
        if f.stem == "expr_vectors":
            continue
        body = json.loads(f.read_text())
        assert body["key"] == f.stem
        assert validate_definition(body, TEMPLATE) == [], f.name
        recompute(body, {})  # empty data must not crash


def test_validate_definition_section_owners():
    """owner_departments is optional; when present it is a list of department names."""
    owned = json.loads(json.dumps(MINI))
    owned["sections"][0]["owner_departments"] = ["Quality"]
    owned["sections"][1]["owner_departments"] = ["Development", "Tool Engineer"]
    assert validate_definition(owned, TEMPLATE) == []
    for bad in ([], "Quality", ["Quality", ""], [7]):
        owned["sections"][0]["owner_departments"] = bad
        problems = validate_definition(owned, TEMPLATE)
        assert any("section header: owner_departments" in p for p in problems), bad


def test_validate_definition_signature_entries():
    """An entry is one role or several joined by "|" (any one of them signs)."""
    body = json.loads(json.dumps(MINI))
    for good in (["md", "pm"], ["sales"], ["pm|sales"], ["md", "pm|sales", "quality"]):
        body["signatures"] = good
        assert validate_definition(body, TEMPLATE) == [], good
    body["signatures"] = ["pm|boss"]
    assert any("unknown role boss" in p for p in validate_definition(body, TEMPLATE))
    body["signatures"] = ["pm", "pm|sales"]
    assert any("role pm is named twice" in p for p in validate_definition(body, TEMPLATE))
    body["signatures"] = [["pm", "sales"]]   # a list is not the notation
    assert any("unknown role" in p for p in validate_definition(body, TEMPLATE))


def test_comment_if_no_in_definition_and_on_submit():
    """A choice field may name the field of its section that must hold text when the answer is No."""
    body = {"key": "c", "version": 1, "title": "C", "cardinality": "single", "required_for_submit": ["s.name"], "sections": [
        {"id": "s", "title": "S", "kind": "fields", "fields": [
            {"id": "name", "label": "Name", "type": "text"},
            {"id": "q1", "label": "1", "type": "choice", "options": ["Yes", "No"], "comment_if_no": "why"},
            {"id": "q2", "label": "2", "type": "choice", "options": ["Yes", "No"], "comment_if_no": "why"},
            {"id": "q3", "label": "3", "type": "choice", "options": ["Yes", "No"]},
            {"id": "why", "label": "Why", "type": "multiline"}]},
        {"id": "t", "title": "T", "kind": "table", "columns": [{"id": "c", "label": "C", "type": "text"}]}]}
    assert validate_definition(body, TEMPLATE) == []
    assert missing_for_submit(body, {"s": {"name": "n", "q1": "No", "q2": "No", "q3": "No"}}) == ["s.why (No on q1, q2)"]
    assert missing_for_submit(body, {"s": {"q1": "Yes", "q2": "No", "why": " \n"}}) == ["s.name", "s.why (No on q2)"]
    assert missing_for_submit(body, {"s": {"name": "n", "q1": "No", "q2": "No", "why": "because"}}) == []
    assert missing_for_submit(body, {"s": {"name": "n", "q1": "Yes", "q3": "No"}}) == []
    assert missing_for_submit(body, {"s": {"name": "n"}}) == []

    def problems(**field):
        bad = json.loads(json.dumps(body))
        bad["sections"][0]["fields"][1].update(field)
        return validate_definition(bad, TEMPLATE)
    assert any("comment_if_no names no other field" in p for p in problems(comment_if_no="nope"))
    assert any("comment_if_no names no other field" in p for p in problems(comment_if_no="q1"))
    assert any("comment_if_no needs a choice field with the option No" in p for p in problems(options=["Yes", "Maybe"]))
    assert any("comment_if_no needs a choice field with the option No" in p for p in problems(type="text"))
    bad = json.loads(json.dumps(body))
    bad["sections"][1]["columns"][0].update(type="choice", options=["Yes", "No"], comment_if_no="c")
    assert any("comment_if_no needs a choice field" in p for p in validate_definition(bad, TEMPLATE))


FEASIBILITY_OWNERS = {
    "header": ["Project Manager", "Sales"],
    "checklist_pm": ["Project Manager"], "checklist_sales": ["Sales"], "checklist_quality": ["Quality"],
    "checklist_purchasing": ["Purchasing"], "checklist_logistics": ["Logistics"],
    "risks_pm_sales": ["Project Manager", "Sales"], "risks_quality": ["Quality"],
    "risks_purchasing_logistics": ["Purchasing", "Logistics"],
    # Operations is held by Management: the Operations Manager department is retired (prod, 2026-12-02)
    "risks_engineering": ["Development", "Tool Engineer"], "risks_operations": ["Management"],
    "conclusion": ["Project Manager", "Sales"],
}
FEASIBILITY_QUESTIONS = {
    "checklist_pm": [1, 2, 3, 4, 5, 6, 7, 8, 10, 11], "checklist_sales": [9, 21, 22, 23],
    "checklist_quality": [12, 13, 14, 15, 16, 17], "checklist_purchasing": [18, 19], "checklist_logistics": [20],
}
FEASIBILITY_STARRED = {2, 3, 5, 6, 7, 8, 9, 11, 14, 15, 18, 20, 22}


def test_feasibility_agreement_definition():
    """FM-SAL-0001-01 as a form: header, the 23 questions per owner, a risks table per
    owner block, the conclusion, one sign-off by PM or Sales."""
    body = json.loads((DEFINITIONS_DIR / "feasibility_agreement.json").read_text())
    assert (body["key"], body["version"], body["cardinality"]) == ("feasibility_agreement", 1, "single")
    assert body["title"] == "New Project Team Feasibility Agreement"
    assert body["implements"] == "FM-SAL-0001-01 Rev. 08/29/24"
    assert body["sep_items"] == ["K0/RG1:1"] and body["signatures"] == ["pm|sales"]
    sections = {s["id"]: s for s in body["sections"]}
    # every section has its owner: nothing in this form is open to everyone
    assert {sid: s.get("owner_departments") for sid, s in sections.items()} == FEASIBILITY_OWNERS

    header = {f["id"]: f for f in sections["header"]["fields"]}
    assert list(header) == [
        "project_no", "customer", "evaluation_date", "originated_by", "study_due_date", "part_number", "part_name",
        "product_type", "offer_number", "origin", "rfq_received", "rfq_version", "annual_volume", "lifetime_years",
        "chance_to_win", "sop", "eop", "ppap", "delivery_term"]
    assert header["project_no"]["prefill"] == "project.code" and header["project_no"]["readonly"] is True
    assert len(header["product_type"]["options"]) == 3 and len(header["origin"]["options"]) == 4

    seen = []
    for sid, numbers in FEASIBILITY_QUESTIONS.items():
        fields = sections[sid]["fields"]
        assert [f["id"] for f in fields] == [f"q{n}" for n in numbers] + ["comments"], sid
        assert fields[-1]["type"] == "multiline"
        for f, n in zip(fields, numbers):
            assert f["type"] == "choice" and f["options"] == ["Yes", "No"], f["id"]
            starred = n in FEASIBILITY_STARRED
            # the question keeps its number; a starred one says that a "No" needs a comment
            assert f["label"].startswith(f"{n}*. " if starred else f"{n}. "), f["label"]
            assert ("needs a comment" in f.get("help", "")) == starred, f["id"]
            assert f.get("comment_if_no") == ("comments" if starred else None), f["id"]
            seen.append(n)
    assert sorted(seen) == list(range(1, 24))

    for sid in ("risks_pm_sales", "risks_quality", "risks_purchasing_logistics", "risks_engineering", "risks_operations"):
        cols = {c["id"]: c for c in sections[sid]["columns"]}
        assert sections[sid]["kind"] == "table" and list(cols) == ["risk", "probability", "impact", "measure", "exposure"]
        assert cols["probability"]["options"] == cols["impact"]["options"] == ["High", "Medium", "Low"]

    conclusion = {f["id"]: f for f in sections["conclusion"]["fields"]}
    assert list(conclusion) == ["result", "remarks"] and len(conclusion["result"]["options"]) == 3
    assert body["required_for_submit"] == ["conclusion.result"]
    # the paper form's leftover of another company is gone, and no role Christoph dropped came back
    text = json.dumps(body)
    assert "Cemm" not in text and "at KTX" in sections["checklist_pm"]["fields"][3]["label"]
    assert "Management Systems" not in text and "Production" not in text and "Operations Manager" not in text


async def test_loader_warns_about_owner_departments_nobody_can_hold(session_factory, seed, caplog):
    """A missing or retired owner department locks its sections for everyone but an
    admin (a typo looks the same): one warning per definition, never a failure."""
    import logging
    from app.forms.loader import warn_unusable_owner_departments
    from app.models.workflow import Department
    body = {"key": "owned", "sections": [
        {"id": "a", "owner_departments": ["Quality", "Qualty"]},
        {"id": "b", "owner_departments": ["Purchasing"]},
        {"id": "c"}]}
    fine = {"key": "fine", "sections": [{"id": "a", "owner_departments": ["Quality"]}, {"id": "b"}]}
    async with session_factory() as s:
        s.add_all([Department(name="Quality", flow_type="action", is_active=True),
                   Department(name="Purchasing", flow_type="action", is_active=False)])
        await s.commit()
        with caplog.at_level(logging.WARNING, logger="app.forms.loader"):
            assert await warn_unusable_owner_departments(s, [body, fine, MINI]) == 1
        assert [r.getMessage() for r in caplog.records] == [
            "Form definition owned: owner department not usable: Purchasing (retired), Qualty (missing). "
            "Only an admin can fill its sections."]
        # the loader runs the check on every start and still loads everything
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="app.forms.loader"):
            assert await load_definitions(s) >= 7
        await s.commit()
        messages = [r.getMessage() for r in caplog.records]
        assert len(messages) == 1 and messages[0].startswith("Form definition feasibility_agreement: owner department not usable: ")
        assert "Purchasing (retired)" in messages[0] and "Quality" not in messages[0] and "Management (missing)" in messages[0]


async def test_loader_is_idempotent(session_factory, seed):
    async with session_factory() as s:
        n1 = await load_definitions(s)
        await s.commit()
    async with session_factory() as s:
        n2 = await load_definitions(s)
        await s.commit()
        rows = (await s.execute(select(FormDefinition))).scalars().all()
        latest = await latest_definitions(s)
    assert n1 >= 6 and n2 == 0
    assert len(rows) == n1 and len(latest) == n1
