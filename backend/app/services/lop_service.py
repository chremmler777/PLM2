"""Project LOP: PM tasks, assignment by department, comments, history.

Later tasks plug other line kinds (SEP items, risks, PDB topics) into the
small extension points below: `_text_and_label` (what the line says and where
it comes from) and `_state` (the rule inputs, e.g. a source that closed).
Datetimes are naive UTC.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo
from typing import Optional

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models.entities import Plant, Project, User
from app.models.lop import (
    DETAILS_MAX, LOP_STATUSES, TITLE_MAX, LopComment, LopEvent, LopFile, LopLine,
    LopLineEquipment, LopLineOwner,
)
from app.models.workflow import Department, ProjectResponsible
from app.services import lop_rules as rules
from app.services.project_team_service import ProjectTeamService, is_live_member

PM_DEPARTMENT = "Project Manager"
_UNSET = object()
FIRST_DATE_REASON = "first date set by the PM"
CONFIRMED_REASON = "confirmed by the PM"
# a reopen made by the sync or follow_pdb, not by a person: not "reopened"
SYSTEM_REOPEN_REASON = "open again at the source"


def reserved_reasons() -> tuple[str, ...]:
    """Reasons the system writes and the KPIs or the sync treat specially; a
    person may not type them (compared trimmed and case-insensitive)."""
    from app.services.lop_sources import GATE_CLOSED_REASON, RISK_ROW_REASON
    return (FIRST_DATE_REASON, RISK_ROW_REASON, SYSTEM_REOPEN_REASON, GATE_CLOSED_REASON)


class LopError(Exception):
    status_code = 400


class LopNotFound(LopError):
    status_code = 404


class LopForbidden(LopError):
    status_code = 403


class LopConflict(LopError):
    status_code = 409


def _zone() -> ZoneInfo:
    return ZoneInfo(get_settings().lop_timezone)


def _today() -> date:
    """The business date: today in the LOP time zone (the one source of
    "today" for the LOP)."""
    return datetime.now(_zone()).date()


def to_local(dt: Optional[datetime]) -> Optional[datetime]:
    """A stored naive UTC datetime as an aware one in the LOP time zone."""
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc).astimezone(_zone())


def local_date(dt: datetime) -> date:
    """The business date of a stored naive UTC datetime."""
    return to_local(dt).date()


def _iso(v) -> Optional[str]:
    return v.isoformat() if v is not None else None


def _uname(u: Optional[User]) -> Optional[str]:
    return (u.full_name or u.username) if u is not None else None


def pdb_topic_text(topic: dict) -> str:
    """What a PDB topic says: the issue, and the to-do when there is one."""
    issue = (topic.get("issue") or "").strip()
    todo = (topic.get("todo") or "").strip()
    return f"{issue}\nTo do: {todo}" if issue and todo else (issue or todo)


def pdb_topic_flags(topic: dict) -> tuple[bool, bool]:
    """(placeholder, blocking) of a live PDB topic.

    PDB sends both flags since its 2026-12-14 feed (placeholder = a template
    line nobody filled, e.g. "Sampling issue 1-6"; blocking = real, open and
    not committed to a date). An older PDB sends neither: then no topic is a
    placeholder and a topic blocks unless Engineering committed it to a date
    (handover_impact "committed" or a committed_until day). A placeholder
    never blocks."""
    raw_placeholder = topic.get("placeholder")
    placeholder = bool(raw_placeholder) if raw_placeholder is not None else False
    raw_blocking = topic.get("blocking")
    if raw_blocking is not None:
        blocking = bool(raw_blocking)
    else:
        impact = topic.get("handover_impact")
        committed = (isinstance(impact, str) and impact.strip().lower() == "committed") \
            or bool(topic.get("committed_until"))
        blocking = not committed
    return placeholder, blocking and not placeholder


def _pdb_fields(topic: Optional[dict]) -> dict:
    """The live PDB columns of a topic line; empty values when PDB data is not at hand.
    `blocking` and `placeholder` only when PDB data is at hand (a pinned line
    keeps its own `blocking` otherwise)."""
    t = topic or {}
    impact = t.get("handover_impact")
    flags = {}
    if topic is not None:
        placeholder, blocking = pdb_topic_flags(topic)
        flags = {"placeholder": placeholder, "blocking": blocking}
    return {
        **flags,
        # PDB's own word: fundamental | committed | null (older PDB: a bool)
        "pdb_handover_impact": impact if isinstance(impact, str) else None,
        "tool_number": t.get("tool_number"),
        "age_days": (t.get("age_days") or 0) if topic else None,
        "escalation_level": t.get("escalation_level"),
        "escalated": bool(t.get("escalated")),
        "committed_until": t.get("committed_until"),
        "last_log_at": t.get("last_log_at"),
        "handover_impact": bool(t.get("handover_impact")),
        "pdb_department": t.get("department"),
        "pdb_live": topic is not None,
    }


@dataclass
class LineContext:
    """Everything line_dict needs besides the line itself, loaded in bulk."""
    user_id: int
    can_manage: bool
    today: date
    users: dict[int, User] = field(default_factory=dict)
    departments: dict[int, str] = field(default_factory=dict)
    last_comments: dict[int, dict] = field(default_factory=dict)
    reopened: set[int] = field(default_factory=set)
    # line id -> what its source says (SEP item, risk row); see lop_sources
    sources: dict[int, dict] = field(default_factory=dict)
    # PDB topic id (str) -> the live topic row; only the /pdb route fills it
    pdb: dict[str, dict] = field(default_factory=dict)
    # project id -> held_on of its newest closed meeting
    last_meeting: dict[int, date] = field(default_factory=dict)
    # project id -> its newest meeting {id, held_on, open}
    meetings: dict[int, dict] = field(default_factory=dict)
    # line id -> mark in the project's open meeting
    marks: dict[int, str] = field(default_factory=dict)
    # line id -> user ids of its additional owners, in the order they were added
    owners: dict[int, list[int]] = field(default_factory=dict)
    # line id -> its linked equipment (equipment_dict rows), by number
    equipment: dict[int, list[dict]] = field(default_factory=dict)
    # line id -> number of attached files
    file_counts: dict[int, int] = field(default_factory=dict)


#: What a line can be linked to: the project's items in PLM. Articles since
#: Christoph 2026-11-16 ("add linking article").
EQUIPMENT_CATEGORIES = ("tool", "gauge", "assembly_equipment", "article")


def equipment_dict(part) -> dict:
    """A tool, gauge, station or EOAT as the LOP shows it. kind: tool, gauge,
    eoat (assembly equipment numbered <tool>-1x) or assembly_equipment;
    tool_number: the tool it belongs to by its number (a tool: itself)."""
    from app.services.equipment_numbering import classify, parse_equipment_number
    kind, tool_number = part.item_category, None
    if kind == "article":                       # an article number is not <tool>-<op code>
        return {"id": part.id, "part_number": part.part_number, "name": part.name,
                "kind": kind, "tool_number": None,
                "customer_part_number": part.customer_part_number}
    try:
        tool_number, op_code = parse_equipment_number(part.part_number)
        if part.item_category == "assembly_equipment" and op_code and classify(op_code) == "eoat":
            kind = "eoat"
    except ValueError:
        pass                                    # a number outside the scheme: no tool, plain kind
    return {"id": part.id, "part_number": part.part_number, "name": part.name,
            "kind": kind, "tool_number": tool_number, "customer_part_number": None}


def clean_title(raw: Optional[str]) -> str:
    """The title, trimmed. Empty or longer than the column is a plain 400."""
    title = (raw or "").strip()
    if not title:
        raise LopError("A title is required")
    if len(title) > TITLE_MAX:
        raise LopError(f"The title is too long: {len(title)} characters, {TITLE_MAX} are allowed. "
                       "Keep the title short and put the rest into Details.")
    return title


def clean_details(raw: Optional[str]) -> Optional[str]:
    """The details text, trimmed; blank is None."""
    details = (raw or "").strip() or None
    if details and len(details) > DETAILS_MAX:
        raise LopError(f"The details are too long: {len(details)} characters, {DETAILS_MAX} are allowed. "
                       "Attach the rest as a file.")
    return details


class LopService:
    # ---------------------------------------------------------------- access
    @staticmethod
    async def get_project(session: AsyncSession, project_id: int, user: User,
                          *, need_lop: bool = True) -> Project:
        """The project within the caller's organization; 404 when it does not
        exist or (need_lop) has not switched LOP on."""
        p = (await session.execute(
            select(Project).join(Plant, Plant.id == Project.plant_id).where(
                Project.id == project_id,
                Plant.organization_id == user.organization_id))).scalar_one_or_none()
        if p is None or (need_lop and not p.lop_enabled):
            raise LopNotFound("Project not found")
        return p

    @staticmethod
    async def _pm_department_id(session: AsyncSession) -> Optional[int]:
        return (await session.execute(
            select(Department.id).where(Department.name == PM_DEPARTMENT))).scalar_one_or_none()

    @staticmethod
    async def can_manage(session: AsyncSession, user: User, project_id: int) -> bool:
        """Admin, or the project's Project Manager (responsible or backup)."""
        if user.effective_role == "admin":
            return True
        pm_dept = await LopService._pm_department_id(session)
        if pm_dept is None:
            return False
        row = (await session.execute(select(ProjectResponsible).where(
            ProjectResponsible.project_id == project_id,
            ProjectResponsible.department_id == pm_dept))).scalar_one_or_none()
        return row is not None and user.id in (row.user_id, row.backup_user_id)

    @staticmethod
    async def team_user_ids(session: AsyncSession, project_id: int) -> set[int]:
        """Live members of the project team (responsible or named backup)."""
        rows = (await session.execute(
            select(ProjectResponsible, Department.name)
            .join(Department, Department.id == ProjectResponsible.department_id)
            .where(ProjectResponsible.project_id == project_id))).all()
        out: set[int] = set()
        for row, dept_name in rows:
            for uid in (row.user_id, row.backup_user_id):
                if uid is not None and await is_live_member(session, uid, dept_name):
                    out.add(uid)
        return out

    @staticmethod
    async def is_team_member(session: AsyncSession, user: User, project_id: int) -> bool:
        return user.id in await LopService.team_user_ids(session, project_id)

    # ------------------------------------------------------------ assignment
    @staticmethod
    async def resolve_responsible(session: AsyncSession, project_id: int,
                                  department_id: Optional[int]) -> tuple[Optional[int], bool]:
        """(user id, is_default). The department's team responsible; else the
        project's Project Manager (default); else nobody. No department, no one."""
        if department_id is None:
            return None, False              # no department: nothing to resolve
        name = (await session.get(Department, department_id)).name
        uid = await ProjectTeamService.responsible_user_id(
            session, project_id, name, backup=True)
        if uid is not None:
            return uid, False
        pm = await ProjectTeamService.responsible_user_id(
            session, project_id, PM_DEPARTMENT, backup=True)
        return (pm, True) if pm is not None else (None, False)

    @staticmethod
    async def _check_department(session: AsyncSession, department_id: int) -> Department:
        d = await session.get(Department, department_id)
        if d is None or not d.is_active:
            raise LopError("Department not found")
        return d

    @staticmethod
    async def _check_responsible(session: AsyncSession, project_id: int, uid: int) -> None:
        if uid not in await LopService.team_user_ids(session, project_id):
            raise LopError("The responsible person must be in the project team")

    # ---------------------------------------------------- additional owners
    @staticmethod
    async def owner_ids(session: AsyncSession, line_id: int) -> list[int]:
        """The line's additional owners, in the order they were added."""
        return list((await session.execute(
            select(LopLineOwner.user_id).where(LopLineOwner.line_id == line_id)
            .order_by(LopLineOwner.id))).scalars().all())

    @staticmethod
    async def set_additional_owners(session: AsyncSession, line: LopLine, user: User,
                                    ids: Optional[list[int]], reason: Optional[str] = None) -> bool:
        """Replace the line's additional owners with `ids` (team members only;
        the main owner and repeats are dropped). Each add and remove is an
        event; a person who was added gets a badge. True when the list changed.
        The caller commits."""
        wanted: list[int] = []
        for uid in ids or []:
            if uid != line.responsible_id and uid not in wanted:
                wanted.append(uid)
        team = await LopService.team_user_ids(session, line.project_id)
        if any(uid not in team for uid in wanted):
            raise LopError("An additional owner must be in the project team")
        rows = list((await session.execute(
            select(LopLineOwner).where(LopLineOwner.line_id == line.id))).scalars().all())
        have = {r.user_id: r for r in rows}
        gone = [r for r in rows if r.user_id not in wanted]
        new = [uid for uid in wanted if uid not in have]
        if not gone and not new:
            return False
        names = {u.id: _uname(u) for u in (await session.execute(select(User).where(
            User.id.in_([r.user_id for r in gone] + new)))).scalars().all()}
        for r in gone:
            LopService._event(session, line, user, "additional_owner", names.get(r.user_id), None, reason)
            await session.delete(r)
        text = await LopService._line_text(session, line) if new else ""
        for uid in new:
            session.add(LopLineOwner(line_id=line.id, user_id=uid, added_by=user.id))
            LopService._event(session, line, user, "additional_owner", None, names.get(uid), reason)
            await LopService._badge(session, uid, user.id, line.project_id,
                                    "you are an additional owner of a line", text)
        return True

    # ------------------------------------------------------------- equipment
    @staticmethod
    async def project_equipment(session: AsyncSession, project_id: int) -> list[dict]:
        """The project's articles, tools, gauges and assembly equipment in PLM,
        by number: what a line can be linked to."""
        from app.models.part import Part
        rows = (await session.execute(
            select(Part).where(Part.project_id == project_id,
                               Part.item_category.in_(EQUIPMENT_CATEGORIES))
            .order_by(Part.part_number, Part.id))).scalars().all()
        return [equipment_dict(p) for p in rows]

    @staticmethod
    async def set_equipment(session: AsyncSession, line: LopLine, user: User,
                            ids: Optional[list[int]], reason: Optional[str] = None) -> bool:
        """Replace the line's linked equipment with `ids` (tools, gauges and
        assembly equipment of the line's project; repeats dropped). Each add
        and remove is an event. True when the list changed. The caller commits."""
        from app.models.part import Part
        wanted = list(dict.fromkeys(ids or []))
        parts = {p.id: p for p in (await session.execute(
            select(Part).where(Part.id.in_(wanted)))).scalars().all()} if wanted else {}
        if any(i not in parts or parts[i].project_id != line.project_id
               or parts[i].item_category not in EQUIPMENT_CATEGORIES for i in wanted):
            raise LopError("A line can only be linked to articles, tools, gauges and assembly equipment "
                           "of this project in PLM")
        rows = list((await session.execute(
            select(LopLineEquipment).where(LopLineEquipment.line_id == line.id))).scalars().all())
        have = {r.part_id for r in rows}
        gone = [r for r in rows if r.part_id not in wanted]
        new = [i for i in wanted if i not in have]
        if not gone and not new:
            return False
        if gone:
            parts.update({p.id: p for p in (await session.execute(select(Part).where(
                Part.id.in_([r.part_id for r in gone])))).scalars().all()})

        def words(part_id: int) -> str:
            p = parts.get(part_id)
            return f"{p.part_number} {p.name}" if p is not None else f"item {part_id}"
        for r in gone:
            LopService._event(session, line, user, "equipment", words(r.part_id), None, reason)
            await session.delete(r)
        for i in new:
            session.add(LopLineEquipment(line_id=line.id, part_id=i, added_by=user.id))
            LopService._event(session, line, user, "equipment", None, words(i), reason)
        return True

    # ---------------------------------------------------------------- badges
    @staticmethod
    async def _line_text(session: AsyncSession, line: LopLine) -> str:
        from app.services import lop_sources
        src = (await lop_sources.load_sources(session, [line])).get(line.id)
        text = src["text"] if src is not None else line.title
        return (text or "").strip()

    @staticmethod
    async def _badge(session: AsyncSession, recipient_id: Optional[int], actor_id: Optional[int],
                     project_id: int, title: str, body: str) -> None:
        """An in-app notice (kind lop_event, never mailed) about a change on a
        project's LOP; nothing when nobody is named or the actor is the recipient."""
        if recipient_id is None or recipient_id == actor_id:
            return
        from app.services.lop_meetings import lop_link
        from app.services.notification_service import NotificationService
        code = (await session.get(Project, project_id)).code
        await NotificationService.notify_users(
            session, [recipient_id], f"LOP {code}: {title}", body, lop_link(project_id),
            kind="lop_event")

    @staticmethod
    async def notify_assigned(session: AsyncSession, actor: User, lines: list[LopLine]) -> None:
        """Tell each responsible person that lines were given to them: one
        badge per person (one line: its text; several: the count and the first
        few texts). The caller commits."""
        by_person: dict[int, list[LopLine]] = {}
        for ln in lines:
            if ln.responsible_id is not None and ln.responsible_id != actor.id:
                by_person.setdefault(ln.responsible_id, []).append(ln)
        for uid, mine in by_person.items():
            texts = [await LopService._line_text(session, ln) for ln in mine[:5]]
            if len(mine) == 1:
                title, body = "new line for you", texts[0]
            else:
                title = f"{len(mine)} new lines for you"
                body = "\n".join(f"- {t}" for t in texts) + (
                    f"\n... and {len(mine) - 5} more" if len(mine) > 5 else "")
            await LopService._badge(session, uid, actor.id, mine[0].project_id, title, body)

    @staticmethod
    async def notify_done_check(session: AsyncSession, actor_id: Optional[int], line: LopLine) -> None:
        pm = await ProjectTeamService.responsible_user_id(
            session, line.project_id, PM_DEPARTMENT, backup=True)
        await LopService._badge(session, pm, actor_id, line.project_id, "reported as done, please check",
                                await LopService._line_text(session, line))

    @staticmethod
    async def notify_reopened(session: AsyncSession, actor_id: Optional[int], line: LopLine) -> None:
        await LopService._badge(session, line.responsible_id, actor_id, line.project_id,
                                "line open again", await LopService._line_text(session, line))

    # ----------------------------------------------------------------- write
    @staticmethod
    def _event(session: AsyncSession, line: LopLine, user: User, field_: str,
               old, new, reason: Optional[str] = None) -> None:
        session.add(LopEvent(
            line_id=line.id, user_id=user.id, field=field_, reason=reason,
            old_value=None if old is None else str(old),
            new_value=None if new is None else str(new)))

    @staticmethod
    def _touch(line: LopLine, user: User) -> None:
        line.last_update_at = datetime.utcnow()
        line.last_update_by = user.id

    @staticmethod
    async def create_task(session: AsyncSession, user: User, project_id: int, *,
                          title: str, details: Optional[str] = None,
                          department_id: Optional[int] = None,
                          due_date: Optional[date] = None,
                          next_check_date: Optional[date] = None,
                          responsible_id: Optional[int] = None,
                          additional_owner_ids: Optional[list[int]] = None,
                          equipment_ids: Optional[list[int]] = None,
                          blocking: bool = False) -> LopLine:
        await LopService.get_project(session, project_id, user)
        if not await LopService.can_manage(session, user, project_id):
            raise LopForbidden("Only the Project Manager creates lines")
        title = clean_title(title)
        details = clean_details(details)
        if department_id is not None:
            await LopService._check_department(session, department_id)
        if responsible_id is not None:
            await LopService._check_responsible(session, project_id, responsible_id)
            is_default = False
        else:
            responsible_id, is_default = await LopService.resolve_responsible(
                session, project_id, department_id)
        has_date = due_date is not None or next_check_date is not None
        line = LopLine(
            project_id=project_id, kind="task", title=title, details=details,
            department_id=department_id, responsible_id=responsible_id,
            responsible_is_default=is_default, due_date=due_date,
            first_due_date=due_date, next_check_date=next_check_date,
            status="open" if department_id is not None and has_date else "new",
            blocking=bool(blocking), created_by=user.id)
        LopService._touch(line, user)
        line.created_at = line.last_update_at
        session.add(line)
        await session.flush()
        LopService._event(session, line, user, "created", None, title)
        if additional_owner_ids:
            await LopService.set_additional_owners(session, line, user, additional_owner_ids)
        if equipment_ids:
            await LopService.set_equipment(session, line, user, equipment_ids)
        await LopService.mark_in_meeting(session, line)
        await LopService.notify_assigned(session, user, [line])
        await session.commit()
        return line

    @staticmethod
    async def mark_in_meeting(session: AsyncSession, line: LopLine, *, moved: bool = False) -> None:
        """While the project's LOP meeting is open, record that the line was
        worked on (lop_meetings.auto_mark). The caller commits."""
        from app.services import lop_meetings
        await lop_meetings.LopMeetings.auto_mark(session, line, moved=moved)

    @staticmethod
    async def update_line(session: AsyncSession, user: User, line_id: int, body: dict,
                          reason: Optional[str] = None) -> LopLine:
        """body holds only the fields the caller sent. The Project Manager
        (or an admin) changes anything; the responsible person may only set
        done_check."""
        line = await LopService.get_line(session, user, line_id)
        manage = await LopService.can_manage(session, user, line.project_id)
        if not manage:
            only_done = set(body) == {"status"} and body["status"] == "done_check"
            owner = line.responsible_id == user.id or (
                only_done and user.id in await LopService.owner_ids(session, line.id))
            if not (only_done and owner and line.status != "closed"):
                raise LopForbidden("Only the Project Manager changes a line; "
                                   "its owners can report it as done")
        if body.get("clear_responsible") and body.get("responsible_id") is not None:
            raise LopError("Clear the responsible or name one, not both")
        from app.services import lop_sources
        await lop_sources.assert_editable(session, line)        # 409 when the SEP gate is closed
        reason = (reason or "").strip() or None
        if reason and reason.lower() in {r.lower() for r in reserved_reasons()}:
            raise LopError(f'"{reason}" is a reserved reason; please say in your own words why')
        old_status = line.status
        changed = False
        old_dates = (line.due_date, line.next_check_date)
        old_responsible = line.responsible_id

        if "title" in body:
            if line.kind != "task":
                raise LopError("Only a PM task has its own title")
            title = clean_title(body["title"])
            if title != line.title:
                LopService._event(session, line, user, "title", line.title, title, reason)
                line.title, changed = title, True

        if "details" in body:
            details = clean_details(body["details"])
            if details != line.details:
                LopService._event(session, line, user, "details", line.details, details, reason)
                line.details, changed = details, True

        if "department_id" in body:
            new_dept = body["department_id"]
            if new_dept is not None:
                await LopService._check_department(session, new_dept)
            if new_dept != line.department_id:
                LopService._event(session, line, user, "department",
                                  await LopService._dept_name(session, line.department_id),
                                  await LopService._dept_name(session, new_dept), reason)
                line.department_id, changed = new_dept, True
                if (new_dept is not None and body.get("responsible_id") is None
                        and not body.get("clear_responsible")):
                    uid, dflt = await LopService.resolve_responsible(
                        session, line.project_id, new_dept)
                    await LopService._set_responsible(session, line, user, uid, dflt, reason)

        if body.get("clear_responsible"):
            changed |= await LopService._set_responsible(session, line, user, None, False, reason)
        elif body.get("responsible_id") is not None:
            await LopService._check_responsible(session, line.project_id, body["responsible_id"])
            changed |= await LopService._set_responsible(
                session, line, user, body["responsible_id"], False, reason)

        if body.get("blocking") is not None:
            if line.kind == "pdb_topic":
                raise LopError("A PDB topic is blocking or not in PDB: commit it to a date there")
            new_blocking = bool(body["blocking"])
            if new_blocking != bool(line.blocking):
                LopService._event(session, line, user, "blocking",
                                  "yes" if line.blocking else "no",
                                  "yes" if new_blocking else "no", reason)
                line.blocking, changed = new_blocking, True

        if "equipment_ids" in body:
            changed |= await LopService.set_equipment(
                session, line, user, body["equipment_ids"], reason)
        if "additional_owner_ids" in body:
            changed |= await LopService.set_additional_owners(
                session, line, user, body["additional_owner_ids"], reason)
        if line.responsible_id != old_responsible and line.responsible_id is not None:
            # the new main owner is not also an additional owner
            rest = [uid for uid in await LopService.owner_ids(session, line.id)
                    if uid != line.responsible_id]
            await LopService.set_additional_owners(session, line, user, rest, reason)

        if "due_date" in body:
            new_due = body["due_date"]
            if line.due_is_default:
                # the first date the PM sets is the baseline, not a move
                if line.due_date is not None or new_due is not None:
                    LopService._event(session, line, user, "due_date", line.due_date,
                                      new_due, FIRST_DATE_REASON)
                line.due_date = line.first_due_date = new_due
                line.due_is_default, changed = False, True
            elif new_due != line.due_date:
                if line.first_due_date is None:
                    line.first_due_date = new_due       # the first date, no reason
                elif not reason:
                    raise LopError("Moving a due date needs a reason")
                LopService._event(session, line, user, "due_date", line.due_date, new_due, reason)
                line.due_date, line.due_is_default, changed = new_due, False, True

        if "next_check_date" in body:
            # allowed without a reason; the event is written even for the same
            # date so that every re-set can be counted later
            LopService._event(session, line, user, "next_check_date",
                              line.next_check_date, body["next_check_date"], reason)
            line.next_check_date, changed = body["next_check_date"], True

        if "status" in body:
            new_status = body["status"]
            if new_status not in LOP_STATUSES:
                raise LopError("Unknown status")
            if new_status == "closed" and line.kind == "pdb_topic":
                raise LopError("A pinned PDB topic cannot be closed here: it is closed in PDB and closes here by itself")
            if new_status != line.status:
                LopService._apply_status(line, user, new_status)
                await lop_sources.push_status(session, line, user, old_status, new_status)
                LopService._event(session, line, user, "status", old_status, new_status, reason)
                changed = True
                if new_status == "done_check":
                    await LopService.notify_done_check(session, user.id, line)
                elif old_status in ("done_check", "closed") and new_status != "closed" and (
                        old_status == "closed" or new_status in ("open", "in_work")):
                    await LopService.notify_reopened(session, user.id, line)
        elif (line.status == "new" and line.department_id is not None
              and (line.due_date is not None or line.next_check_date is not None)):
            line.status = "open"                        # now it has a department and a date
            LopService._event(session, line, user, "status", "new", "open", reason)

        if line.responsible_id != old_responsible:
            await LopService.notify_assigned(session, user, [line])
        if changed or line.status != old_status:
            LopService._touch(line, user)
            await LopService.mark_in_meeting(
                session, line,
                moved=(line.due_date, line.next_check_date) != old_dates or "next_check_date" in body)
        await session.commit()
        return line

    @staticmethod
    def _apply_status(line: LopLine, user: User, new_status: str) -> None:
        line.status = new_status
        if new_status == "closed":
            line.closed_at, line.closed_by = datetime.utcnow(), user.id
        else:
            line.closed_at = line.closed_by = None      # a reopened line keeps dates and history

    @staticmethod
    async def _set_responsible(session: AsyncSession, line: LopLine, user: User,
                               uid: Optional[int], is_default: bool, reason) -> bool:
        """True when the responsible person really changed, or the PM confirmed
        the default name (the same person sent again)."""
        differs = uid != line.responsible_id
        if differs:
            old = await session.get(User, line.responsible_id) if line.responsible_id else None
            new = await session.get(User, uid) if uid else None
            LopService._event(session, line, user, "responsible", _uname(old), _uname(new), reason)
        confirmed = (not differs and uid is not None and line.responsible_is_default
                     and not is_default)
        if confirmed:
            name = _uname(await session.get(User, uid))
            LopService._event(session, line, user, "responsible_id", name, name, CONFIRMED_REASON)
        line.responsible_id, line.responsible_is_default = uid, is_default
        return differs or confirmed

    @staticmethod
    async def _dept_name(session: AsyncSession, department_id: Optional[int]) -> Optional[str]:
        if department_id is None:
            return None
        d = await session.get(Department, department_id)
        return d.name if d else None

    @staticmethod
    async def add_comment(session: AsyncSession, user: User, line_id: int, text: str) -> LopComment:
        line = await LopService.get_line(session, user, line_id)
        if not (await LopService.can_manage(session, user, line.project_id)
                or await LopService.is_team_member(session, user, line.project_id)):
            raise LopForbidden("Only the project team comments on a line")
        text = (text or "").strip()
        if not text:
            raise LopError("A comment needs text")
        c = LopComment(line_id=line.id, user_id=user.id, text=text)
        session.add(c)
        LopService._touch(line, user)
        await LopService.mark_in_meeting(session, line)
        await session.commit()
        return c

    # ------------------------------------------------------------ PDB topics
    @staticmethod
    async def pinned_topic_lines(session: AsyncSession, project_id: int) -> list[LopLine]:
        return list((await session.execute(select(LopLine).where(
            LopLine.project_id == project_id, LopLine.kind == "pdb_topic")
            .order_by(LopLine.id))).scalars().all())

    @staticmethod
    async def pin_pdb_topic(session: AsyncSession, user: User, project_id: int, topic: dict, *,
                            responsible_id: Optional[int] = None,
                            due_date: Optional[date] = None,
                            next_check_date: Optional[date] = None) -> tuple[LopLine, bool]:
        """(line, created). The Project Manager gives an open PDB topic a
        responsible person (given, else the team member of its PDB department,
        else the project's PM as default) and a due or next-check date. The line keeps the issue
        text as a snapshot; PDB stays the source of the topic."""
        from app.services import lop_sources
        from app.services.lop_departments import PDB_DEPARTMENT_MAP, department_id_for
        dept_id = await department_id_for(session, PDB_DEPARTMENT_MAP, topic.get("department"))
        if responsible_id is not None:
            await LopService._check_responsible(session, project_id, responsible_id)
            is_default = False
        else:
            responsible_id, is_default = await LopService.resolve_responsible(
                session, project_id, dept_id)
        if responsible_id is None:
            pm = await ProjectTeamService.responsible_user_id(
                session, project_id, PM_DEPARTMENT, backup=True)
            if pm is None:
                raise LopError("The topic needs a responsible person: name one "
                               "(the project has no Project Manager to fall back on)")
            responsible_id, is_default = pm, True
        now = datetime.utcnow()
        line = LopLine(
            project_id=project_id, kind="pdb_topic", ref_key=str(topic["id"]),
            title=(str(topic.get("issue") or topic.get("todo") or "").strip() or "PDB topic")[:500],
            department_id=dept_id, responsible_id=responsible_id,
            responsible_is_default=is_default, due_date=due_date, first_due_date=due_date,
            next_check_date=next_check_date, status="open", blocking=pdb_topic_flags(topic)[1],
            created_by=user.id, created_at=now, last_update_at=now, last_update_by=user.id)
        line, created = await lop_sources._insert_line(session, line)
        if created:
            LopService._event(session, line, user, "created", None, f"PDB topic {topic['id']}")
            await LopService.notify_assigned(session, user, [line])
        await session.commit()
        return line, created

    @staticmethod
    async def follow_pdb(session: AsyncSession, project_id: int, open_ids: set[str]) -> list[LopLine]:
        """Pins follow PDB's full open list (only call it after PDB answered):
        a pin whose topic left the list closes ("closed in PDB"), one whose
        topic is back reopens. Returns all pinned lines."""
        lines = await LopService.pinned_topic_lines(session, project_id)
        now = datetime.utcnow()
        changed = False
        for ln in lines:
            gone = ln.ref_key not in open_ids
            if gone and ln.status != "closed":
                session.add(LopEvent(line_id=ln.id, user_id=None, field="status",
                                     old_value=ln.status, new_value="closed in PDB"))
                ln.status, ln.closed_at, ln.closed_by = "closed", now, None
            elif not gone and ln.status == "closed":
                session.add(LopEvent(line_id=ln.id, user_id=None, field="status",
                                     old_value="closed", new_value="open",
                                     reason=SYSTEM_REOPEN_REASON))
                ln.status, ln.closed_at, ln.closed_by = "open", None, None
            else:
                continue
            ln.last_update_at, ln.last_update_by = now, None
            changed = True
        if changed:
            await session.commit()
        return lines

    # ------------------------------------------------------------------ read
    @staticmethod
    async def get_line(session: AsyncSession, user: User, line_id: int) -> LopLine:
        line = await session.get(LopLine, line_id)
        if line is None:
            raise LopNotFound("Line not found")
        await LopService.get_project(session, line.project_id, user)
        return line

    @staticmethod
    async def history(session: AsyncSession, user: User, line_id: int) -> list[dict]:
        """Comments and events, newest first."""
        line = await LopService.get_line(session, user, line_id)
        comments = (await session.execute(
            select(LopComment).where(LopComment.line_id == line.id))).scalars().all()
        events = (await session.execute(
            select(LopEvent).where(LopEvent.line_id == line.id))).scalars().all()
        uids = {x.user_id for x in (*comments, *events) if x.user_id}
        users = {u.id: u for u in (await session.execute(
            select(User).where(User.id.in_(uids)))).scalars().all()} if uids else {}
        items = [{"type": "comment", "id": c.id, "user_id": c.user_id,
                  "user_name": _uname(users.get(c.user_id)), "text": c.text,
                  "created_at": _iso(c.created_at)} for c in comments]
        items += [{"type": "event", "id": e.id, "user_id": e.user_id,
                   "user_name": _uname(users.get(e.user_id)), "field": e.field,
                   "old_value": e.old_value, "new_value": e.new_value, "reason": e.reason,
                   "created_at": _iso(e.created_at)} for e in events]
        items.sort(key=lambda i: (i["created_at"], i["type"] == "event", i["id"]), reverse=True)
        return items

    @staticmethod
    async def lines_for_project(session: AsyncSession, project_id: int, view: str) -> list[LopLine]:
        q = select(LopLine).where(LopLine.project_id == project_id)
        q = q.where(LopLine.status == "closed") if view == "closed" else q.where(LopLine.status != "closed")
        return list((await session.execute(
            q.order_by(LopLine.due_date.is_(None), LopLine.due_date, LopLine.id))).scalars().all())

    @staticmethod
    async def my_open_lines(session: AsyncSession, user: User) -> list[tuple[LopLine, Project]]:
        rows = (await session.execute(
            select(LopLine, Project).join(Project, Project.id == LopLine.project_id)
            .join(Plant, Plant.id == Project.plant_id)
            .where(or_(LopLine.responsible_id == user.id,
                       LopLine.id.in_(select(LopLineOwner.line_id)
                                      .where(LopLineOwner.user_id == user.id))),
                   LopLine.status != "closed",
                   Project.lop_enabled.is_(True),
                   Plant.organization_id == user.organization_id)
            .order_by(LopLine.due_date.is_(None), LopLine.due_date, LopLine.id))).all()
        return [(line, p) for line, p in rows]

    @staticmethod
    async def managed_departments(session: AsyncSession, user: User) -> list[Department]:
        """The active departments the user manages (wf_departments.manager_id)."""
        return list((await session.execute(
            select(Department).where(Department.manager_id == user.id,
                                     Department.is_active.is_(True))
            .order_by(Department.sort_order, Department.name))).scalars().all())

    @staticmethod
    async def open_lines_of_departments(session: AsyncSession, user: User,
                                        department_ids: list[int]) -> list[tuple[LopLine, Project]]:
        """Every open line of these departments across the LOP projects of the
        user's organization, whoever owns it: late first comes from the caller."""
        if not department_ids:
            return []
        rows = (await session.execute(
            select(LopLine, Project).join(Project, Project.id == LopLine.project_id)
            .join(Plant, Plant.id == Project.plant_id)
            .where(LopLine.department_id.in_(department_ids),
                   LopLine.status != "closed",
                   Project.lop_enabled.is_(True),
                   Plant.organization_id == user.organization_id)
            .order_by(LopLine.due_date.is_(None), LopLine.due_date, LopLine.id))).all()
        return [(line, p) for line, p in rows]

    @staticmethod
    async def context(session: AsyncSession, user: User, lines: list[LopLine],
                      *, can_manage: bool) -> LineContext:
        ctx = LineContext(user_id=user.id, can_manage=can_manage, today=_today())
        if not lines:
            return ctx
        ids = [ln.id for ln in lines]
        uids = {x for ln in lines for x in (ln.responsible_id, ln.last_update_by, ln.closed_by) if x}
        for line_id, uid in (await session.execute(
                select(LopLineOwner.line_id, LopLineOwner.user_id)
                .where(LopLineOwner.line_id.in_(ids)).order_by(LopLineOwner.id))).all():
            ctx.owners.setdefault(line_id, []).append(uid)
            uids.add(uid)
        comments = (await session.execute(
            select(LopComment).where(LopComment.line_id.in_(ids))
            .order_by(LopComment.created_at, LopComment.id))).scalars().all()
        for c in comments:                                # last one per line wins
            ctx.last_comments[c.line_id] = {"id": c.id, "text": c.text, "user_id": c.user_id,
                                            "created_at": _iso(c.created_at)}
            if c.user_id:
                uids.add(c.user_id)
        if uids:
            ctx.users = {u.id: u for u in (await session.execute(
                select(User).where(User.id.in_(uids)))).scalars().all()}
        for c in ctx.last_comments.values():
            c["user_name"] = _uname(ctx.users.get(c["user_id"]))
        dept_ids = {ln.department_id for ln in lines if ln.department_id}
        if dept_ids:
            ctx.departments = dict((await session.execute(
                select(Department.id, Department.name).where(Department.id.in_(dept_ids)))).all())
        from app.models.part import Part
        for line_id, part in (await session.execute(
                select(LopLineEquipment.line_id, Part)
                .join(Part, Part.id == LopLineEquipment.part_id)
                .where(LopLineEquipment.line_id.in_(ids))
                .order_by(Part.part_number, Part.id))).all():
            ctx.equipment.setdefault(line_id, []).append(equipment_dict(part))
        ctx.file_counts = dict((await session.execute(
            select(LopFile.line_id, func.count(LopFile.id))
            .where(LopFile.line_id.in_(ids), LopFile.is_deleted.is_(False))
            .group_by(LopFile.line_id))).all())
        from app.services import lop_sources
        ctx.sources = await lop_sources.load_sources(session, lines)
        ctx.reopened = set((await session.execute(
            select(LopEvent.line_id).where(
                LopEvent.line_id.in_(ids), LopEvent.field == "status",
                LopEvent.old_value == "closed", LopEvent.new_value != "closed",
                or_(LopEvent.reason.is_(None),
                    LopEvent.reason != SYSTEM_REOPEN_REASON)))).scalars().all())
        from app.models.lop import LopMeeting, LopMeetingMark
        pids = {ln.project_id for ln in lines}
        # only the newest meeting and the newest closed meeting per project
        def newest(*where):
            rn = func.row_number().over(
                partition_by=LopMeeting.project_id,
                order_by=(LopMeeting.held_on.desc(), LopMeeting.id.desc())).label("rn")
            sub = select(LopMeeting.id, rn).where(LopMeeting.project_id.in_(pids), *where).subquery()
            return select(LopMeeting).join(sub, sub.c.id == LopMeeting.id).where(sub.c.rn == 1)
        for m in (await session.execute(newest())).scalars().all():
            ctx.meetings[m.project_id] = {"id": m.id, "held_on": m.held_on.isoformat(),
                                          "open": m.closed_at is None}
        for m in (await session.execute(
                newest(LopMeeting.closed_at.is_not(None)))).scalars().all():
            ctx.last_meeting[m.project_id] = m.held_on
        open_ids = [d["id"] for d in ctx.meetings.values() if d["open"]]
        if open_ids:
            ctx.marks = dict((await session.execute(
                select(LopMeetingMark.line_id, LopMeetingMark.mark)
                .where(LopMeetingMark.meeting_id.in_(open_ids)))).all())
        return ctx

    # ----------------------------------------------------------- line_dict
    @staticmethod
    def _text_and_label(line: LopLine, ctx: Optional[LineContext] = None) -> tuple[Optional[str], str]:
        """What the line says and where it comes from. SEP items and risks
        read their source (lop_sources). A pinned PDB topic says what PDB says
        now, or the text kept at pin time when PDB data is not at hand."""
        src = ctx.sources.get(line.id) if ctx is not None else None
        if src is not None:
            return src["text"], src["label"]
        if line.kind == "pdb_topic":
            live = ctx.pdb.get(line.ref_key) if ctx is not None else None
            return (pdb_topic_text(live) if live else line.title), "PDB topic"
        return line.title, "PM"

    @staticmethod
    def _display_status(line: LopLine, ctx: LineContext) -> str:
        """The line's status, or closed when its source closed (SEP item done,
        gate closed, risk finished or removed) and a sync has not caught up."""
        src = ctx.sources.get(line.id)
        return "closed" if src is not None and src["closed"] else line.status

    @staticmethod
    def _state(line: LopLine, ctx: LineContext) -> rules.LineState:
        """The rule inputs. Task 5/6 read a source's own closed state here."""
        resp = ctx.users.get(line.responsible_id) if line.responsible_id else None
        return rules.LineState(
            kind=line.kind, status=LopService._display_status(line, ctx), responsible_id=line.responsible_id,
            responsible_active=bool(resp and resp.is_active), due_date=line.due_date,
            first_due_date=line.first_due_date, next_check_date=line.next_check_date,
            last_update_at=to_local(line.last_update_at), closed_at=to_local(line.closed_at),
            pinned=line.kind == "pdb_topic",
            reopened=line.id in ctx.reopened)

    @staticmethod
    def line_dict(line: LopLine, ctx: LineContext) -> dict:
        s = LopService._state(line, ctx)
        today, stale_days = ctx.today, get_settings().lop_stale_days
        text, label = LopService._text_and_label(line, ctx)
        src = ctx.sources.get(line.id) or {}
        status = LopService._display_status(line, ctx)
        created_on = local_date(line.created_at or datetime.utcnow())
        d = {
            "id": line.id, "project_id": line.project_id, "kind": line.kind,
            "ref_key": line.ref_key, "title": line.title, "details": line.details,
            "file_count": ctx.file_counts.get(line.id, 0),
            "equipment": ctx.equipment.get(line.id, []),
            "department_id": line.department_id, "responsible_id": line.responsible_id,
            "responsible_is_default": line.responsible_is_default,
            "due_date": _iso(line.due_date), "first_due_date": _iso(line.first_due_date),
            "due_is_default": line.due_is_default, "next_check_date": _iso(line.next_check_date),
            "blocking": bool(line.blocking), "placeholder": False,
            "status": status, "closed_at": _iso(line.closed_at), "closed_by": line.closed_by,
            "last_update_at": _iso(line.last_update_at), "last_update_by": line.last_update_by,
            "created_at": _iso(line.created_at), "created_by": line.created_by,
            "source_label": label, "text": text, "source_context": src.get("context"),
            "source_closed": bool(src.get("closed")),
            "department_name": ctx.departments.get(line.department_id),
            "responsible_name": _uname(ctx.users.get(line.responsible_id)),
            "additional_owners": [{"id": uid, "name": _uname(ctx.users.get(uid))}
                                  for uid in ctx.owners.get(line.id, [])],
            "days_late": rules.days_late(s, today),
            "late": rules.is_late(s, today),
            "stale": rules.is_stale(s, today, stale_days),
            "under_control": rules.under_control(s),
            "group": rules.group_of(s, today, stale_days,
                                   ctx.last_meeting.get(line.project_id), created_on),
            "moved": line.due_date != line.first_due_date,
            "reopened": s.reopened,
            "meeting": ctx.meetings.get(line.project_id),
            "meeting_mark": ctx.marks.get(line.id),
            "last_comment": ctx.last_comments.get(line.id),
            "can_manage": ctx.can_manage,
            "can_report": ((line.responsible_id == ctx.user_id
                            or ctx.user_id in ctx.owners.get(line.id, []))
                           and status != "closed"
                           and not ctx.can_manage),
        }
        if line.kind == "pdb_topic":
            d.update(pinned=True, **_pdb_fields(ctx.pdb.get(line.ref_key)))
        return d

    @staticmethod
    def pdb_topic_dict(topic: dict, ctx: LineContext) -> dict:
        """An open PDB topic nobody pinned: a reference with no name and no
        date. Never late, never stale, group "pdb"."""
        s = rules.LineState(
            kind="pdb_topic", status="open", responsible_id=None, responsible_active=False,
            due_date=None, first_due_date=None, next_check_date=None,
            last_update_at=None, closed_at=None, pinned=False)
        stale_days = get_settings().lop_stale_days
        return {
            "id": None, "project_id": None, "kind": "pdb_topic", "ref_key": str(topic["id"]),
            "title": None, "details": None, "file_count": 0, "equipment": [],
            "department_id": None, "responsible_id": None,
            "responsible_is_default": False, "due_date": None, "first_due_date": None,
            "due_is_default": False, "next_check_date": None, "status": "open",
            "blocking": False, "placeholder": False,
            "closed_at": None, "closed_by": None, "last_update_at": None, "last_update_by": None,
            "created_at": None, "created_by": None, "source_label": "PDB topic",
            "text": pdb_topic_text(topic), "source_context": None, "source_closed": False,
            "department_name": topic.get("department"), "responsible_name": None,
            "additional_owners": [],
            "days_late": 0, "late": rules.is_late(s, ctx.today),
            "stale": rules.is_stale(s, ctx.today, stale_days),
            "under_control": rules.under_control(s),
            "group": rules.group_of(s, ctx.today, stale_days, None, ctx.today),
            "moved": False, "reopened": False, "last_comment": None,
            "can_manage": ctx.can_manage, "can_report": False, "pinned": False,
            **_pdb_fields(topic),
        }
