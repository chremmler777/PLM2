"""Load JSON form definitions into form_definitions (insert-only, idempotent)."""
from __future__ import annotations

import json
import logging
from pathlib import Path

from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession

from app.forms.rights import owner_departments
from app.models.forms import FormDefinition
from app.models.workflow import Department

logger = logging.getLogger(__name__)
DEFINITIONS_DIR = Path(__file__).resolve().parents[1] / "data" / "forms"


def read_definition_files() -> list[dict]:
    out = []
    for f in sorted(DEFINITIONS_DIR.glob("*.json")):
        if f.stem == "expr_vectors":
            continue
        out.append(json.loads(f.read_text()))
    return out


async def warn_unusable_owner_departments(session: AsyncSession, bodies: list[dict]) -> int:
    """Log one warning per definition that names an owner department which is
    missing or retired in wf_departments: nobody can hold it on a project
    team, so its sections would be locked for everyone but an admin (a typo
    in the definition looks the same). Returns the number of warnings."""
    wanted = set().union(*(owner_departments(b) for b in bodies)) if bodies else set()
    if not wanted:
        return 0
    active = dict((await session.execute(
        select(Department.name, Department.is_active).where(Department.name.in_(sorted(wanted))))).all())
    warned = 0
    for body in bodies:
        unusable = [f"{d} ({'retired' if d in active else 'missing'})"
                    for d in sorted(owner_departments(body)) if not active.get(d)]
        if unusable:
            logger.warning("Form definition %s: owner department not usable: %s. Only an admin can fill its sections.",
                           body["key"], ", ".join(unusable))
            warned += 1
    return warned


async def load_definitions(session: AsyncSession) -> int:
    existing = {(k, v) for k, v in (await session.execute(
        select(FormDefinition.key, FormDefinition.version))).all()}
    inserted = 0
    bodies = read_definition_files()
    await warn_unusable_owner_departments(session, bodies)
    for body in bodies:
        if (body["key"], body["version"]) in existing:
            continue
        session.add(FormDefinition(
            key=body["key"], version=body["version"], title=body["title"],
            implements=body.get("implements"), cardinality=body.get("cardinality", "single"),
            gate_items=bool(body.get("gate_items", False)), body=body,
        ))
        inserted += 1
    if inserted:
        await session.flush()
        logger.info("Loaded %d form definition version(s)", inserted)
    return inserted


async def latest_definitions(session: AsyncSession) -> list[FormDefinition]:
    sub = select(FormDefinition.key, func.max(FormDefinition.version).label("v")).group_by(FormDefinition.key).subquery()
    rows = (await session.execute(
        select(FormDefinition).join(sub, (FormDefinition.key == sub.c.key) & (FormDefinition.version == sub.c.v))
        .order_by(FormDefinition.title)
    )).scalars().all()
    return list(rows)


async def latest_definition(session: AsyncSession, key: str) -> FormDefinition | None:
    return (await session.execute(
        select(FormDefinition).where(FormDefinition.key == key).order_by(FormDefinition.version.desc()).limit(1)
    )).scalar_one_or_none()
