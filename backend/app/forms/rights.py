"""Who may change which section of a form instance, and who may submit it.

A section may name its `owner_departments` in the definition. Such a section
may be changed only by an admin, or by the responsible or backup of one of
those departments on the project team of the instance's project. A section
without the setting is open to everyone, as before.

A form with owned sections is submitted and reopened by an admin or by
whoever may change every section that holds a `required_for_submit` path:
the people who answer for what has to be complete. A form without owned
sections is submitted and reopened by everyone, as before.

A signature role that is tied to a department (pm, quality, sales) is signed
on a form with owned sections only by who holds that department on this
project's team, or by an admin. Forms without owned sections keep the check
of app/forms/service.py (any member of the department).
"""
from __future__ import annotations

from typing import Iterable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.forms.validate import signature_roles
from app.models import User
from app.models.workflow import Department, ProjectResponsible
from app.services.project_team_service import is_live_member

# The department a signing role is tied to; md and dt are tied to none.
SIGNATURE_DEPARTMENTS = {"pm": "Project Manager", "quality": "Quality", "sales": "Sales"}


def owned_sections(body: dict) -> dict[str, list[str]]:
    """Section id -> owner departments, for the sections that name any."""
    return {s["id"]: s["owner_departments"] for s in body.get("sections", []) if s.get("owner_departments")}


def owner_departments(body: dict) -> set[str]:
    """Every department a section of this definition names as owner."""
    return {d for owners in owned_sections(body).values() for d in owners}


async def team_people(db: AsyncSession, project_id: int, departments: Iterable[str]) -> dict[str, list[int]]:
    """Per department the user ids of its responsible and its backup on the
    project team, in that order. A stale seat (the user is inactive or left
    the department, or the department is retired) is left out: the test of
    LopService.team_user_ids. A department nobody holds has an empty list."""
    team: dict[str, list[int]] = {d: [] for d in departments}
    if not team:
        return team
    rows = (await db.execute(
        select(Department.name, ProjectResponsible.user_id, ProjectResponsible.backup_user_id)
        .join(ProjectResponsible, ProjectResponsible.department_id == Department.id)
        .where(ProjectResponsible.project_id == project_id, Department.name.in_(list(team))))).all()
    for department, responsible, backup in rows:
        for uid in (responsible, backup):
            if uid is not None and await is_live_member(db, uid, department):
                team[department].append(uid)
    return team


def _locked(owned: dict[str, list[str]], team: dict[str, list[int]], user: User) -> list[str]:
    # the admin rule of LopService.can_manage: an admin acting as a department is not one
    if user.effective_role == "admin":
        return []
    return [sid for sid, owners in owned.items() if not any(user.id in team[d] for d in owners)]


def _submit_departments(body: dict, owned: dict[str, list[str]], locked: list[str]) -> list[str]:
    required = dict.fromkeys(path.split(".")[0] for path in body.get("required_for_submit", []))
    return list(dict.fromkeys(d for sid in required if sid in locked for d in owned[sid]))


async def locked_sections(db: AsyncSession, body: dict, project_id: int, user: User) -> list[str]:
    """Ids of the sections this user may not change, in definition order."""
    owned = owned_sections(body)
    if not owned:
        return []
    return _locked(owned, await team_people(db, project_id, owner_departments(body)), user)


async def submit_departments(db: AsyncSession, body: dict, project_id: int, user: User) -> list[str]:
    """Empty when this user may submit and reopen the form. Otherwise the
    owner departments of the sections with `required_for_submit` paths that
    the user may not change: one of them, or an admin, has to do it."""
    owned = owned_sections(body)
    return _submit_departments(body, owned, await locked_sections(db, body, project_id, user))


def _holds_seat(team: dict[str, list[int]], role: str, user: User) -> bool:
    department = SIGNATURE_DEPARTMENTS.get(role)
    return department is None or user.effective_role == "admin" or user.id in team[department]


async def may_sign_on_team(db: AsyncSession, project_id: int, role: str, user: User) -> bool:
    """Signing a form with owned sections: a role tied to a department is for
    who holds that department on this project's team (responsible or backup),
    or an admin. A role tied to no department (md, dt) stays open."""
    department = SIGNATURE_DEPARTMENTS.get(role)
    return _holds_seat(await team_people(db, project_id, [department] if department else []), role, user)


async def reader_rights(db: AsyncSession, body: dict, project_id: int, user: User) -> dict:
    """What the instance answer tells its reader: `locked_sections` (may not
    change), `can_submit` (may submit and reopen), `sign_roles` (the roles of
    the definition this reader may sign as) and `section_owners`, per owned
    section [{department, people}] with the names of who holds the department
    on the project team (empty: nobody does). A form without owned sections
    carries no `sign_roles`: its signing check is not about the team."""
    owned = owned_sections(body)
    if not owned:
        return {"locked_sections": [], "can_submit": True, "section_owners": {}}
    signing = [role for entry in body.get("signatures", []) for role in signature_roles(entry)]
    team = await team_people(db, project_id, owner_departments(body) | {
        SIGNATURE_DEPARTMENTS[r] for r in signing if r in SIGNATURE_DEPARTMENTS})
    ids = {uid for people in team.values() for uid in people}
    names = {u.id: u.full_name or u.username for u in (await db.execute(
        select(User).where(User.id.in_(ids)))).scalars().all()} if ids else {}
    locked = _locked(owned, team, user)
    return {
        "locked_sections": locked,
        "can_submit": not _submit_departments(body, owned, locked),
        "sign_roles": [role for role in signing if _holds_seat(team, role, user)],
        "section_owners": {sid: [{"department": d, "people": [names[uid] for uid in team[d]]} for d in owners]
                           for sid, owners in owned.items()},
    }
