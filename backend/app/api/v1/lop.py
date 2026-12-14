"""Project LOP (list of open points): PM tasks, comments, history.
Everything under /v1/lop. Everyone logged in reads; writes follow the rules
in app/services/lop_service.py."""
import logging
from datetime import date
from typing import Literal, Optional

import os

from fastapi import APIRouter, Depends, File, HTTPException, Query, Response, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.dependencies import get_current_user
from app.models import User, get_db
from app.services import lop_export, lop_files, lop_kpi, lop_sources, lop_tool_status, pdb_client
from app.services.lop_meetings import LopMeetings
from app.services.lop_service import LopError, LopService, _today, pdb_topic_flags
from app.services.worksheet_export import XLSX_MEDIA_TYPE

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/lop", tags=["lop"])


class LineCreate(BaseModel):
    title: str
    details: Optional[str] = None
    department_id: Optional[int] = None
    due_date: Optional[date] = None
    next_check_date: Optional[date] = None
    responsible_id: Optional[int] = None
    #: More people who own the task with the main owner (the responsible).
    additional_owner_ids: Optional[list[int]] = None
    #: Tools, gauges and assembly equipment of the project in PLM the task is about.
    equipment_ids: Optional[list[int]] = None
    #: Blocks the next status step; a new line is not blocking.
    blocking: bool = False


class LinePatch(BaseModel):
    title: Optional[str] = None
    details: Optional[str] = None
    department_id: Optional[int] = None
    responsible_id: Optional[int] = None
    clear_responsible: bool = False
    #: The full list of additional owners; [] removes them all.
    additional_owner_ids: Optional[list[int]] = None
    #: The full list of linked equipment (PLM item ids); [] removes all links.
    equipment_ids: Optional[list[int]] = None
    due_date: Optional[date] = None
    next_check_date: Optional[date] = None
    status: Optional[Literal["new", "open", "in_work", "done_check", "closed"]] = None
    #: Blocking yes/no (PM or admin; not on PDB topics, PDB decides those).
    blocking: Optional[bool] = None
    reason: Optional[str] = None


class FromSep(BaseModel):
    item_id: Optional[int] = None
    due_date: Optional[date] = None
    gate_id: Optional[int] = None
    only_open: bool = False


class PinIn(BaseModel):
    responsible_id: Optional[int] = None
    due_date: Optional[date] = None
    next_check_date: Optional[date] = None


class SamplingRequestIn(BaseModel):
    #: Any day of the week the sampling is wanted in.
    preferred_week: date
    purpose: Literal["material_test", "validation_mrr", "ecr_validation", "part_demand"] = "validation_mrr"
    note: Optional[str] = None


class MarkIn(BaseModel):
    mark: Literal["updated", "moved", "escalated", "none"]


class CommentIn(BaseModel):
    text: str


def _http(e: LopError) -> HTTPException:
    return HTTPException(status_code=e.status_code, detail=str(e))


async def _one(db: AsyncSession, user: User, line, can_manage: Optional[bool] = None) -> dict:
    if can_manage is None:
        can_manage = await LopService.can_manage(db, user, line.project_id)
    ctx = await LopService.context(db, user, [line], can_manage=can_manage)
    return LopService.line_dict(line, ctx)


async def _in_meeting(db: AsyncSession, lines: list) -> None:
    """Lines the PM just added join the project's open meeting (mark updated)."""
    for ln in lines:
        await LopService.mark_in_meeting(db, ln)
    await db.commit()


@router.get("/mine")
async def mine(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """The caller's open lines across all projects with LOP switched on."""
    rows = await LopService.my_open_lines(db, user)
    # lines whose source closed since the last visit leave the list (no form writes here)
    synced = {p.id for ln, p in rows if ln.kind in lop_sources.SOURCE_KINDS}
    for pid in synced:
        await lop_sources.sync_project_lines(db, pid, user.id, full=False)
    if synced:
        rows = await LopService.my_open_lines(db, user)
    ctx = await LopService.context(db, user, [ln for ln, _ in rows], can_manage=False)
    can_manage: dict[int, bool] = {}          # once per project, not per line (polled every 60 s)
    out = []
    for line, project in rows:
        d = LopService.line_dict(line, ctx)
        if line.project_id not in can_manage:
            can_manage[line.project_id] = await LopService.can_manage(db, user, line.project_id)
        d["can_manage"] = can_manage[line.project_id]
        d["can_report"] = not d["can_manage"] and line.status != "closed"
        d["my_role"] = "main" if line.responsible_id == user.id else "additional"
        d.update(project_code=project.code, project_name=project.name)
        out.append(d)
    return out


@router.get("/departments/mine")
async def my_departments_lines(user: User = Depends(get_current_user),
                               db: AsyncSession = Depends(get_db)):
    """For a department manager (Christoph 2026-11-18: "he needs to see all
    the tasks of his team as a manager"): every open LOP line of the
    departments they manage, across all projects, whoever owns it. View
    only: managing grants no write rights, a row opens the project's LOP.
    {departments: []} = not a manager, the group hides."""
    depts = await LopService.managed_departments(db, user)
    if not depts:
        return {"departments": [], "lines": []}
    rows = await LopService.open_lines_of_departments(db, user, [d.id for d in depts])
    ctx = await LopService.context(db, user, [ln for ln, _ in rows], can_manage=False)
    lines = []
    for line, project in rows:
        d = LopService.line_dict(line, ctx)
        d.update(project_code=project.code, project_name=project.name)
        lines.append(d)
    return {"departments": [{"id": d.id, "name": d.name} for d in depts], "lines": lines}


@router.get("/overview")
async def overview(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """Control KPIs per project and department, for everyone logged in."""
    return await lop_kpi.overview(db, user)


@router.get("/lines")
async def lines_behind_a_number(
        project_id: Optional[int] = Query(None), department_id: Optional[int] = Query(None),
        flag: Optional[Literal["open", "stale", "late", "no_control", "untouched"]] = Query(None),
        user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """The lines behind an overview count (department_id 0 = no department;
    no flag = every line, closed ones too)."""
    try:
        return await lop_kpi.lines(db, user, project_id, department_id, flag)
    except LopError as e:
        raise _http(e)


@router.get("/projects/{project_id}")
async def project_lop(project_id: int, view: Literal["meeting", "open", "closed"] = Query("open"),
                      sync: bool = Query(True),
                      user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """sync=false (the nav chip, on every project page view): lines only follow
    their sources, no risk keys or new risk lines are written."""
    try:
        project = await LopService.get_project(db, project_id, user)
    except LopError as e:
        raise _http(e)
    await lop_sources.sync_project_lines(db, project_id, user.id, full=sync)   # risk rows only
    can_manage = await LopService.can_manage(db, user, project_id)
    # pinned PDB topics are lines like any other (snapshot text, no PDB call)
    lines = await LopService.lines_for_project(db, project_id, view)
    ctx = await LopService.context(db, user, lines, can_manage=can_manage)
    meeting, last_meeting = await LopMeetings.summary(db, project_id)
    return {
        "project": {"id": project.id, "code": project.code, "name": project.name,
                    "lop_enabled": project.lop_enabled},
        "can_manage": can_manage,
        "lines": [LopService.line_dict(ln, ctx) for ln in lines],
        "last_meeting": last_meeting.isoformat() if last_meeting else None,
        "meeting": meeting,
        "untouched": await LopMeetings.untouched_count(db, project_id),
    }


@router.get("/projects/{project_id}/export.xlsx")
async def export_xlsx(project_id: int, view: Literal["meeting", "open", "closed"] = Query("open"),
                      user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """The project's list as Excel: its lines for the view, then (open and
    meeting) every PDB topic nobody pinned. PDB being down only adds a note."""
    try:
        project = await LopService.get_project(db, project_id, user)
    except LopError as e:
        raise _http(e)
    code = project.code
    await lop_sources.sync_project_lines(db, project_id, user.id)
    can_manage = await LopService.can_manage(db, user, project_id)
    topics, note, answered = [], None, False
    if view != "closed":
        if not pdb_client.is_configured():
            note = "PDB is not configured; PDB topics are missing from this list."
        else:
            try:
                topics = await pdb_client.project_topics(code)
                answered = True           # an empty list is an answer too
            except pdb_client.PdbUnavailable:
                note = "PDB could not be reached; PDB topics are missing from this list."
        if answered:
            try:
                await LopService.follow_pdb(db, project_id, {str(t["id"]) for t in topics})
            except Exception:             # the download never fails because of this
                logger.exception("Following PDB failed for project %s", project_id)
                await db.rollback()       # expires loaded rows: re-read what is still needed
                await db.refresh(user)
    lines = await LopService.lines_for_project(db, project_id, view)
    by_id = {str(t["id"]): t for t in topics}
    # same definition as the /pdb route: any open pin line takes its topic off the unpinned list
    pinned = {ln.ref_key for ln in await LopService.pinned_topic_lines(db, project_id)
              if ln.status != "closed"}
    ctx = await LopService.context(db, user, lines, can_manage=can_manage)
    ctx.pdb = by_id
    rows = lop_export.sort_lines([LopService.line_dict(ln, ctx) for ln in lines])
    extra = lop_export.sort_topics([LopService.pdb_topic_dict(t, ctx) for t in topics
                                    if str(t["id"]) not in pinned])
    data = lop_export.build_lop_xlsx(rows, extra, note)
    return Response(data, media_type=XLSX_MEDIA_TYPE,
                    headers={"Content-Disposition": lop_export.content_disposition(code, _today())})


@router.post("/projects/{project_id}/lines", status_code=201)
async def create_line(project_id: int, body: LineCreate,
                      user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    try:
        line = await LopService.create_task(db, user, project_id, **body.model_dump())
    except LopError as e:
        raise _http(e)
    return await _one(db, user, line)


@router.get("/projects/{project_id}/equipment")
async def project_equipment(project_id: int, user: User = Depends(get_current_user),
                            db: AsyncSession = Depends(get_db)):
    """The project's tools, gauges and assembly equipment in PLM: what a line
    can be linked to."""
    try:
        await LopService.get_project(db, project_id, user)
    except LopError as e:
        raise _http(e)
    return await LopService.project_equipment(db, project_id)


@router.get("/projects/{project_id}/sep-candidates")
async def sep_candidates(project_id: int, user: User = Depends(get_current_user),
                         db: AsyncSession = Depends(get_db)):
    """Open SEP items that are not on the LOP yet, by gate."""
    try:
        await LopService.get_project(db, project_id, user)
    except LopError as e:
        raise _http(e)
    return {"gates": await lop_sources.sep_candidates(db, project_id)}


@router.post("/projects/{project_id}/lines/from-sep", status_code=201)
async def add_from_sep(project_id: int, body: FromSep, response: Response,
                       user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """The PM adds one SEP item `{item_id, due_date?}` or all open items of a
    gate `{gate_id, only_open: true}`. Nothing from SEP enters the LOP otherwise."""
    if (body.item_id is None) == (body.gate_id is None):
        raise HTTPException(400, "Send item_id or gate_id")
    try:
        if body.item_id is not None:
            line, created = await lop_sources.add_sep_item(
                db, user, project_id, body.item_id, body.due_date)
            if not created:
                response.status_code = 200
            else:
                await _in_meeting(db, [line])
            return await _one(db, user, line)
        if not body.only_open:
            raise HTTPException(400, "Adding a gate needs only_open: true")
        lines = await lop_sources.add_sep_gate(db, user, project_id, body.gate_id)
        await _in_meeting(db, lines)
    except LopError as e:
        raise _http(e)
    ctx = await LopService.context(db, user, lines, can_manage=True)
    return {"added": len(lines), "lines": [LopService.line_dict(ln, ctx) for ln in lines]}


@router.patch("/lines/{line_id}")
async def patch_line(line_id: int, body: LinePatch,
                     user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    sent = body.model_dump(exclude_unset=True)
    reason = sent.pop("reason", None)
    if sent.get("status") is None:
        sent.pop("status", None)
    if not sent.get("clear_responsible"):
        sent.pop("clear_responsible", None)
    try:
        line = await LopService.update_line(db, user, line_id, sent, reason)
    except LopError as e:
        raise _http(e)
    return await _one(db, user, line)


@router.post("/lines/{line_id}/comments", status_code=201)
async def add_comment(line_id: int, body: CommentIn,
                      user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    try:
        c = await LopService.add_comment(db, user, line_id, body.text)
    except LopError as e:
        raise _http(e)
    return {"id": c.id, "line_id": c.line_id, "user_id": c.user_id, "text": c.text,
            "created_at": c.created_at.isoformat()}


@router.get("/lines/{line_id}/history")
async def history(line_id: int, user: User = Depends(get_current_user),
                  db: AsyncSession = Depends(get_db)):
    try:
        return await LopService.history(db, user, line_id)
    except LopError as e:
        raise _http(e)


# -------------------------------------------------------------------- files
@router.post("/lines/{line_id}/files", status_code=201)
async def attach_files(line_id: int, files: list[UploadFile] = File(...),
                       user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """The project team attaches one or more files of any type to a line."""
    try:
        rows = await lop_files.store(db, user, line_id, files)
        line = await LopService.get_line(db, user, line_id)
        return await lop_files.dicts(db, user, line, rows)
    except LopError as e:
        raise _http(e)


@router.get("/lines/{line_id}/files")
async def list_files(line_id: int, user: User = Depends(get_current_user),
                     db: AsyncSession = Depends(get_db)):
    try:
        return await lop_files.listing(db, user, line_id)
    except LopError as e:
        raise _http(e)


@router.get("/lines/{line_id}/files/{file_id}/download")
async def download_file(line_id: int, file_id: int, user: User = Depends(get_current_user),
                        db: AsyncSession = Depends(get_db)):
    try:
        _, f = await lop_files.get(db, user, line_id, file_id)
    except LopError as e:
        raise _http(e)
    if not os.path.exists(f.stored_path):
        raise HTTPException(404, "File not found")
    return FileResponse(f.stored_path, filename=f.filename,
                        media_type=f.content_type or "application/octet-stream")


@router.delete("/lines/{line_id}/files/{file_id}", status_code=204)
async def remove_file(line_id: int, file_id: int, user: User = Depends(get_current_user),
                      db: AsyncSession = Depends(get_db)):
    """The PM removes any file, everybody else only their own. Soft delete."""
    try:
        await lop_files.remove(db, user, line_id, file_id)
    except LopError as e:
        raise _http(e)


PDB_UNPINNED_SHOWN = 10


@router.get("/projects/{project_id}/pdb")
async def project_pdb(project_id: int, all: bool = Query(False),
                      user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """The project's live PDB status and open topics. Default: escalated,
    blocking and pinned topics plus the 10 oldest of the rest that are not
    template placeholders (`hidden` counts the others, placeholders are only
    counted in `counts`); `all=true` returns every topic. `counts` holds
    blocking / not_blocking / placeholder / escalated_blocking over every
    open topic. PDB being down is `available: false`."""
    try:
        project = await LopService.get_project(db, project_id, user)
    except LopError as e:
        raise _http(e)
    can_manage = await LopService.can_manage(db, user, project_id)
    try:
        topics = await pdb_client.project_topics(project.code)
    except pdb_client.PdbUnavailable as e:
        return {"available": False, "reason": str(e), "status": None, "topics": [], "hidden": 0,
                "counts": None}
    status, status_reason = None, None
    try:
        status = await pdb_client.project_status(project.code)
    except pdb_client.PdbUnavailable as e:
        status_reason = str(e)          # topics still work; only the status block is missing
    # PDB answered with the full open list: pins follow it
    pins = await LopService.follow_pdb(db, project_id, {str(t["id"]) for t in topics})
    pinned = {ln.ref_key: ln for ln in pins if ln.status != "closed"}
    by_id = {str(t["id"]): t for t in topics}
    ctx = await LopService.context(db, user, list(pinned.values()), can_manage=can_manage)
    ctx.pdb = by_id

    def age(t: dict) -> int:
        return t.get("age_days") or 0
    def tie(t: dict) -> int:
        try:
            return -int(t["id"])
        except (TypeError, ValueError):
            return 0
    flags = {str(t["id"]): pdb_topic_flags(t) for t in topics}      # (placeholder, blocking)
    ordered = sorted(topics, key=lambda t: (not t.get("escalated"), -age(t), tie(t)))
    rest = [t for t in ordered if not t.get("escalated") and str(t["id"]) not in pinned
            and not flags[str(t["id"])][1]]
    placeholders = {str(t["id"]) for t in rest if flags[str(t["id"])][0]}
    rest = [t for t in rest if str(t["id"]) not in placeholders]
    left_out = ({str(t["id"]) for t in rest[PDB_UNPINNED_SHOWN:]} | placeholders) if not all else set()
    out = []
    for t in ordered:
        key = str(t["id"])
        if key in left_out:
            continue
        out.append(LopService.line_dict(pinned[key], ctx) if key in pinned
                   else LopService.pdb_topic_dict(t, ctx))
    counts = {
        "blocking": sum(1 for p, b in flags.values() if b),
        "not_blocking": sum(1 for p, b in flags.values() if not b and not p),
        "placeholder": sum(1 for p, _ in flags.values() if p),
        "escalated_blocking": sum(1 for t in topics if t.get("escalated") and flags[str(t["id"])][1]),
    }
    return {"available": True, "reason": None, "status": status,
            "status_reason": status_reason, "topics": out,
            "hidden": len(left_out - placeholders) if not all else 0, "counts": counts}


@router.get("/projects/{project_id}/tool-status")
async def project_tool_status(project_id: int, user: User = Depends(get_current_user),
                              db: AsyncSession = Depends(get_db)):
    """One row per tool for readers outside engineering (German or English
    on the screen): PS / TS letters as PDB holds them, what they mean, the
    blocking points (PDB topics and blocking LOP lines linked to the tool),
    the next blocking point and the next sampling."""
    try:
        project = await LopService.get_project(db, project_id, user)
    except LopError as e:
        raise _http(e)
    head = {"project": {"id": project.id, "code": project.code, "name": project.name}}
    try:
        status = await pdb_client.project_status(project.code)
        topics = await pdb_client.project_topics(project.code)
    except pdb_client.PdbUnavailable as e:
        return {**head, "available": False, "reason": str(e), "tools": [], "legend": lop_tool_status.LEGEND}
    lines = await LopService.lines_for_project(db, project_id, "open")
    ctx = await LopService.context(db, user, lines, can_manage=False)
    line_rows = [LopService.line_dict(ln, ctx) for ln in lines if ln.kind != "pdb_topic"]
    return {**head, "available": True, "reason": None,
            "tools": lop_tool_status.tool_rows(status, topics, line_rows),
            "legend": lop_tool_status.LEGEND}


@router.post("/projects/{project_id}/pdb/{topic_id}/pin")
async def pin_pdb_topic(project_id: int, topic_id: int, body: PinIn, response: Response,
                        user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """The PM gives an open PDB topic a responsible person and a date."""
    try:
        project = await LopService.get_project(db, project_id, user)
        if not await LopService.can_manage(db, user, project_id):
            raise HTTPException(403, "Only the Project Manager pins a PDB topic")
        if body.due_date is None and body.next_check_date is None:
            raise HTTPException(400, "A pinned topic needs a due date or a next-check date")
        try:
            topics = await pdb_client.project_topics(project.code)
        except pdb_client.PdbUnavailable as e:
            raise HTTPException(503, str(e))
        topic = next((t for t in topics if str(t["id"]) == str(topic_id)), None)
        if topic is None:
            raise HTTPException(404, "This topic is not open in PDB")
        line, created = await LopService.pin_pdb_topic(
            db, user, project_id, topic, responsible_id=body.responsible_id,
            due_date=body.due_date, next_check_date=body.next_check_date)
    except LopError as e:
        raise _http(e)
    response.status_code = 201 if created else 200
    if created:
        await _in_meeting(db, [line])
    ctx = await LopService.context(db, user, [line], can_manage=True)
    ctx.pdb = {str(topic["id"]): topic}
    return LopService.line_dict(line, ctx)


@router.post("/projects/{project_id}/pdb/tools/{tool_number}/request-sampling")
async def request_sampling(project_id: int, tool_number: str, body: SamplingRequestIn, response: Response,
                           user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """The PM flags a tool that has no sampling date: PDB gets an open
    sampling request, so the tool stands on Scheduling's list as waiting for
    a slot. One open request per tool; a second flag returns the first."""
    try:
        project = await LopService.get_project(db, project_id, user)
        if not await LopService.can_manage(db, user, project_id):
            raise HTTPException(403, "Only the Project Manager requests a sampling from the LOP")
    except LopError as e:
        raise _http(e)
    if body.preferred_week < _today():
        raise HTTPException(400, "The week asked for is in the past")
    note = (body.note or "").strip()[:1500] or None
    try:
        status = await pdb_client.project_status(project.code)
        tool = next((t for t in status.get("tools") or [] if str(t.get("tool_number")) == tool_number), None)
        if tool is None:
            raise HTTPException(404, "PDB does not list this tool under the project")
        if tool.get("next_sampling"):
            raise HTTPException(409, "This tool already has a sampling on the PDB schedule")
        made = await pdb_client.request_sampling(
            project.code, tool_number=tool_number, preferred_week=body.preferred_week.isoformat(),
            purpose=body.purpose, note=note,
            requested_by=(user.full_name or user.username or user.email))   # PDB shows the requester by name
    except pdb_client.PdbUnavailable as e:
        raise HTTPException(503, str(e))
    created = bool(made.get("created"))
    response.status_code = 201 if created else 200
    logger.info("LOP sampling request: project %s tool %s by user %s (created=%s)",
                project_id, tool_number, user.id, created)
    return {"tool_number": tool_number, "preferred_week": made.get("preferred_week"),
            "purpose": made.get("purpose"), "requested_by": made.get("requested_by"), "created": created}


# ----------------------------------------------------------------- meetings
@router.post("/projects/{project_id}/meetings")
async def start_meeting(project_id: int, response: Response,
                        user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """Start the weekly meeting (PM only). While one is open, it is returned (200)."""
    try:
        m, created = await LopMeetings.start(db, user, project_id)
        out = await LopMeetings.detail(db, m)
    except LopError as e:
        raise _http(e)
    response.status_code = 201 if created else 200
    return out


@router.get("/meetings/{meeting_id}")
async def get_meeting(meeting_id: int, user: User = Depends(get_current_user),
                      db: AsyncSession = Depends(get_db)):
    try:
        return await LopMeetings.detail(db, await LopMeetings.get(db, user, meeting_id))
    except LopError as e:
        raise _http(e)


@router.put("/meetings/{meeting_id}/marks/{line_id}")
async def set_mark(meeting_id: int, line_id: int, body: MarkIn,
                   user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    try:
        row = await LopMeetings.set_mark(db, user, meeting_id, line_id, body.mark)
    except LopError as e:
        raise _http(e)
    return {"line_id": row.line_id, "mark": row.mark, "was_late": row.was_late,
            "was_stale": row.was_stale}


@router.post("/meetings/{meeting_id}/close")
async def close_meeting(meeting_id: int, user: User = Depends(get_current_user),
                        db: AsyncSession = Depends(get_db)):
    try:
        m = await LopMeetings.close(db, user, meeting_id)
        return await LopMeetings.detail(db, m)
    except LopError as e:
        raise _http(e)


@router.post("/meetings/{meeting_id}/minutes")
async def send_minutes(meeting_id: int, user: User = Depends(get_current_user),
                       db: AsyncSession = Depends(get_db)):
    try:
        n = await LopMeetings.send_minutes(db, user, meeting_id)
    except LopError as e:
        raise _http(e)
    return {"sent_to": n}


@router.get("/escalations/mine")
async def my_escalations(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """The escalations the caller has to act on: escalated lines they are
    responsible for, and, where they run the LOP (Project Manager or admin),
    every escalated line of that project and its missing meeting. This is the
    red number on My Tasks and the group on top of that page."""
    from app.models.entities import Plant, Project
    ids = list((await db.execute(
        select(Project.id).join(Plant, Plant.id == Project.plant_id)
        .where(Plant.organization_id == user.organization_id,
               Project.lop_enabled.is_(True)))).scalars().all())
    manages: dict[int, bool] = {}
    out = []
    for e in await LopMeetings.escalations(db, ids):
        pid = e["project_id"]
        if pid not in manages:
            manages[pid] = await LopService.can_manage(db, user, pid)
        own = e["kind"] == "line" and (
            e["line"].get("responsible_id") == user.id
            or any(o["id"] == user.id for o in e["line"].get("additional_owners") or []))
        if own or manages[pid]:
            out.append({**e, "own": own})
    return out


@router.get("/escalations")
async def escalations(project_id: Optional[int] = Query(None),
                      user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """Lines late or stale at two meetings in a row (or marked escalated), and
    projects with no meeting for too long. Projects of the caller's organization."""
    from app.models.entities import Plant, Project
    q = (select(Project.id).join(Plant, Plant.id == Project.plant_id)
         .where(Plant.organization_id == user.organization_id, Project.lop_enabled.is_(True)))
    if project_id is not None:
        q = q.where(Project.id == project_id)
    ids = list((await db.execute(q)).scalars().all())
    return await LopMeetings.escalations(db, ids)
