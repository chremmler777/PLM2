"""Service for the Change Management lifecycle: numbering, CRUD, state machine,
guards, hash-chained audit, assessments, impacted items, sign-off, ECN spawn,
release."""
import hashlib
import json
import re
import logging
from collections import defaultdict
from datetime import date, datetime
from typing import Optional, List

from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.change_cost import (
    ChangeGate, AssessmentActivity, AssessmentCostLine, CostingPosition,
    GATE_KEYS, GATE_DECISIONS, GATE_TARGET_STATUS,
)
from app.models.change import (
    ChangeRequest, ChangeImpactedItem, ChangeAssessment, ChangeChangelog,
    ChangeAttachment, ChangeTransitionDeviation, ChangeMeeting, ChangeConcern,
    CHANGE_TYPES, CHANGE_STATUSES, ASSESSMENT_VERDICTS, CUSTOMER_RESPONSES,
    SIGN_OFF_ROLES, IMPLEMENTATION_MODES, TERMINAL_STATUSES, BLOCKING_LETTERS,
    SCOPING_STATUSES, ATTACHMENT_KINDS, BANK_BUILD_MODES,
)
from app.models.entities import User, Project, Plant
from app.services import assessment_checklist as checklist
from app.services import cm_switches
from app.models.part import Part, PartRevision, PartRelation, PartBOMItem
from app.models.workflow import Department

logger = logging.getLogger(__name__)

#: "Not passed" marker for optional preloaded arguments (None is a value).
_UNSET = object()


def _org_scope(stmt, viewer: Optional[User]):
    """Restrict a ChangeRequest select to the viewer's organization.

    Scoping path: ChangeRequest.project_id -> Project.plant_id ->
    Plant.organization_id. Changes with project_id NULL stay visible to
    everyone (explicit decision - no silent data loss). viewer=None means
    "internal/service caller" and returns the statement unchanged. Admins
    (viewer.effective_role == "admin") also see every organization - mirrors
    the intent already documented on the dead get_org_filter helper in
    app/dependencies/auth.py ("Admins see all organizations"). An admin acting
    as a department is scoped like that department's members: acts-as drops
    the admin bypass everywhere, org visibility included.
    """
    if viewer is None or viewer.effective_role == "admin":
        return stmt
    org_projects = select(Project.id).join(Plant, Project.plant_id == Plant.id).where(
        Plant.organization_id == viewer.organization_id)
    return stmt.where(
        ChangeRequest.project_id.is_(None) | ChangeRequest.project_id.in_(org_projects))

ALLOWED_TRANSITIONS = {
    # 'rejected' is reachable straight from captured: a request can be turned
    # down outright without first being scoped, and forcing it through scoping
    # would demand an impacted set for a change that is dying anyway.
    "captured":          {"scoping", "rejected", "cancelled", "on_hold"},
    # 'approved' straight from scoping is the MOTHER-PLANT side track only
    # (spec §14): no assessment, costing or quote. transition() refuses it
    # for every other origin.
    "scoping":           {"in_assessment", "approved", "rejected", "cancelled",
                          "on_hold"},
    "in_assessment":     {"scoping", "costing", "rejected", "cancelled", "on_hold"},
    # 'approved' straight from costing is the INTERNAL branch (no quote at
    # all). Customer-relevant changes go costing -> quoting -> quoted.
    "costing":           {"quoting", "approved", "on_hold", "cancelled"},
    # Back to costing is the correction path: Sales building the offer is the
    # moment a wrong number gets noticed. Nothing has been offered yet, so
    # there is no customer rejection to record here — that lives after
    # 'quoted'.
    "quoting":           {"quoted", "costing", "on_hold", "cancelled"},
    "quoted":            {"approved", "rejected", "on_hold", "cancelled"},
    "approved":          {"in_implementation", "on_hold", "cancelled"},
    "in_implementation": {"in_validation", "on_hold", "cancelled"},
    "in_validation":     {"released", "in_implementation", "on_hold", "cancelled"},
    "released":          {"closed"},
    "on_hold":           {"captured", "scoping", "in_assessment", "costing", "quoting",
                          "quoted", "approved",
                          "in_implementation", "in_validation", "cancelled"},
    # Rejection is reversible: a change rejected in error goes back to scoping
    # with a memo rather than forcing a whole new change request. Cancellation
    # stays terminal — that is the irreversible one.
    # Reopening stays available right up until the change is closed; closing is
    # the step that makes a rejection final (and, for a customer-relevant one,
    # requires the customer to have been told — see transition()).
    "rejected":          {"scoping", "closed"},
    "closed":            set(),
    "cancelled":         set(),
}

TYPE_DISCIPLINES = {
    # The five disciplines that own physical objects — kept in step with the
    # "ECM Assessment (Physical Part)" template (wf_seed_service), which is the
    # real source; this list only serves databases with no standard mapped yet.
    "physical_part": ["Development", "Tool Engineer", "Manufacturing Engineer",
                      "APQP", "Packaging Engineer"],
    "tooling":       ["Tool Engineer", "Process Engineer", "Manufacturing Engineer"],
    "document_spec": ["Quality", "Project Manager"],
    "process_im":    ["Process Engineer", "Manufacturing Engineer", "Quality"],
    "packaging":     ["Packaging Engineer", "Quality", "Sales"],
}


IMPACT_LOCKED_STATUSES = ("in_implementation", "in_validation", "released",
                          "closed", "rejected", "cancelled")


# my-tasks kinds the cockpit (my_actions) lists under its own name.
# obtain_info (a question to Sales) is NOT the meeting's needs_info (the
# room could not decide): two different errands, both listed.
STAGE_TASK_EQUIV = {"create_quote": "offer_build"}
# Where a stage task is done (mirrors the task list's TASK_TAB).
STAGE_TASK_TAB = {
    "kickoff": "overview", "hold_resume": "overview",
    "scoping_wrapup": "scoping", "impact_confirm": "impacted",
    "customer_response": "overview", "obtain_info": "scoping",
    "close_question": "scoping", "send_rejection": "scoping",
    "costing_input": "costing", "costing_update": "commercial",
    "create_quote": "commercial", "bank_build": "implementation",
    "publish_plan": "implementation", "progress_report": "implementation",
    "escalate_risk": "implementation", "update_quote": "implementation",
    # the internal approval card and the price answer live on the offer
    # (approval) tab in any status (A3-05)
    "sign_off": "overview", "internal_approval": "offer",
    "estimate_low": "offer", "estimate_check": "costing", "price_open": "offer",
    "validation_check": "release", "advance": "overview",
    "deviation_decision": "overview", "routing_deviation_decision": "assessments",
    "not_feasible": "overview",
    # §6 [R3] scope change cards
    "scope_change_decide": "commercial", "revise_offer": "commercial",
    "scope_change_tell": "commercial", "scope_change_question": "commercial",
}

# A finished change's D1 master data and gates are the record: closed,
# cancelled and rejected changes refuse edits to them.
D1_LOCKED_STATUSES = ("closed", "cancelled", "rejected")
D1_FIELDS = ("issuer", "car_line", "is_series", "cm_internal", "cm_external",
             "implementation_mode", "affected_plant_ids")


class ChangeError(ValueError):
    """Raised for invalid change operations; mapped to HTTP 400 in the router."""


class DeviationDecideForbidden(ChangeError):
    """The caller is not among the override's deciders (403, not 400)."""


# What the Sales contact supplies for a customer hand-over (D2): the
# customer's facts, not the lead
KICKOFF_SALES_SUPPLIES = frozenset({
    "description", "quote deadline", "customer file", "at least one attachment",
    "need-by date", "urgent reason"})


class RightsForbidden(ChangeError):
    """esc P3-2: the caller has no right to this act (403, not 400)."""


class AssignForbidden(ChangeError):
    """The caller may not assign this department task (403, not 400)."""


class AcceptForbidden(ChangeError):
    """The caller may not accept this department task: not a member (403)."""


class DeviationRequired(ChangeError):
    """A soft guard refused the hop and no approved transition deviation
    covers it: an approved deviation WOULD let it through. Still a 400, but
    the router can offer (or create) the deviation request instead of a bare
    refusal (final walk P2-3)."""

    def __init__(self, message: str, *, to_status: str, guard_reason: str,
                 pending_deviation_id: Optional[int] = None):
        super().__init__(message)
        self.to_status = to_status
        self.guard_reason = guard_reason
        self.pending_deviation_id = pending_deviation_id


class ChangeService:

    @staticmethod
    async def generate_change_number(session: AsyncSession) -> str:
        year = datetime.utcnow().year
        prefix = f"CR-{year}-"
        result = await session.execute(
            select(func.count()).select_from(ChangeRequest).where(
                ChangeRequest.change_number.like(f"{prefix}%")
            )
        )
        seq = (result.scalar() or 0) + 1
        return f"{prefix}{seq:04d}"

    @staticmethod
    async def _last_entry_hash(session: AsyncSession, change_id: int) -> Optional[str]:
        result = await session.execute(
            select(ChangeChangelog.entry_hash)
            .where(ChangeChangelog.change_id == change_id)
            .order_by(ChangeChangelog.id.desc())
            .limit(1)
        )
        return result.scalar_one_or_none()

    _DEPT_REF = re.compile(r"\b[Dd]ept(?:artment)? (\d+)\b")

    @staticmethod
    async def _named_departments(session: AsyncSession, text: str) -> str:
        """esc P3-6 / F misc: a history line names the department ("Process
        Engineer: our part done"), never its id ("Dept 27: ...")."""
        if not text:
            return text
        ids = {int(m) for m in ChangeService._DEPT_REF.findall(text)}
        if not ids:
            return text
        names = dict((await session.execute(select(Department.id, Department.name)
                                            .where(Department.id.in_(ids)))).all())
        return ChangeService._DEPT_REF.sub(
            lambda m: names.get(int(m.group(1)), m.group(0)), text)

    @staticmethod
    async def append_changelog(
        session: AsyncSession, change: ChangeRequest, action: str,
        description: str, performed_by: int, *, field_name: Optional[str] = None,
        old_value=None, new_value=None, notes: Optional[str] = None,
        for_department_id: Optional[int] = None,
    ) -> ChangeChangelog:
        """for_department_id: the department whose role the act belongs to.
        When the project has another responsible for it (spec §18), the act
        is a backup's stand-in (a member of that department acting for its
        responsible): notes lead with "<backup> for <main>", and a dict
        new_value carries stands_in_for {user_id, name, department_id} next
        to its own keys. Any other new_value keeps its shape (readers parse
        it as the value it is); the notes carry the stand-in then."""
        if for_department_id is not None:
            from app.services.project_team_service import ProjectTeamService
            si = await ProjectTeamService.stand_in(
                session, change.project_id, for_department_id, performed_by)
            if si is not None:
                line = await ProjectTeamService.stand_in_note(session, si, performed_by)
                notes = f"{line}: {notes}" if notes else line
                if isinstance(new_value, dict):
                    new_value = {**new_value, "stands_in_for": si}
        # An admin acting as a PERSON (X-Acts-As-User, 2026-10-26): the row is
        # that person's, so the change history says who really typed it.
        from app.auth.acts_as import current_acts_as
        acting = current_acts_as()
        if acting and acting[1] is None and acting[0] != performed_by:
            real = await session.get(User, acting[0])
            person = await session.get(User, performed_by)
            line = (f"Entered by {(real.full_name or real.username) if real else acting[0]} "
                    f"acting as {(person.full_name or person.username) if person else performed_by}")
            notes = f"{line}: {notes}" if notes else line
        description = await ChangeService._named_departments(session, description)
        prev = await ChangeService._last_entry_hash(session, change.id)
        old_s = json.dumps(old_value) if old_value is not None else None
        new_s = json.dumps(new_value) if new_value is not None else None
        performed_at = datetime.utcnow()
        payload = "|".join([
            str(change.id), action, field_name or "", old_s or "", new_s or "",
            str(performed_by), performed_at.isoformat(), prev or "",
        ])
        entry_hash = hashlib.sha256(payload.encode()).hexdigest()
        entry = ChangeChangelog(
            change_id=change.id, action=action, action_description=description,
            field_name=field_name, old_value=old_s, new_value=new_s,
            performed_by=performed_by, performed_at=performed_at, notes=notes,
            previous_hash=prev, entry_hash=entry_hash,
        )
        session.add(entry)
        from app.services.audit_service import AuditService  # local import avoids cycle
        await AuditService.record(
            session, entity_type="change", entity_id=change.id, action=action,
            user_id=performed_by, old_values=old_value, new_values=new_value,
            correlation_id=change.change_number,
        )
        return entry

    @staticmethod
    async def decide_gate(
        session: AsyncSession, change: ChangeRequest, gate_key: str,
        decision: str, user_id: int, *, remark: Optional[str] = None,
    ) -> ChangeGate:
        if change.status in D1_LOCKED_STATUSES:
            raise ChangeError(
                f"The change is {change.status}: its gates can no longer be decided")
        if gate_key not in GATE_KEYS:
            raise ChangeError(f"Unknown gate '{gate_key}'")
        if decision not in GATE_DECISIONS:
            raise ChangeError(f"Invalid gate decision '{decision}'")
        row = (await session.execute(
            select(ChangeGate).where(
                (ChangeGate.change_id == change.id) & (ChangeGate.gate_key == gate_key))
        )).scalar_one_or_none()
        if row is None:
            row = ChangeGate(change_id=change.id, gate_key=gate_key)
            session.add(row)
        row.decision = decision
        row.decided_by = user_id
        row.decided_at = datetime.utcnow()
        row.remark = remark
        await session.flush()
        await ChangeService.append_changelog(
            session, change, "gate_decided", f"Gate {gate_key}: {decision}", user_id,
            field_name=f"gate_{gate_key}", new_value=decision, notes=remark,
        )
        return row

    @staticmethod
    async def propose_transition_deviation(
        session: AsyncSession, change: ChangeRequest, to_status: str,
        reason: str, user_id: int, *, guard_key: Optional[str] = None,
        reason_code: Optional[str] = None,
    ) -> ChangeTransitionDeviation:
        """Ask for an override (a transition deviation). With COMMERCIAL_V2
        (C6) it is bound to ONE soft rule that holds the hop now: the one
        named (guard_key), else the first rule nobody asked to override yet.
        Nothing to override is refused, so a request is never a blank cheque."""
        if to_status not in CHANGE_STATUSES:
            raise ChangeError(f"Unknown status '{to_status}'")
        if not reason or not reason.strip():
            raise ChangeError("A reason is required to ask for an override")
        from app.services import cm_switches
        from app.services.cm_rules import OVERRIDE_REASONS, rule_label
        bound = None
        if cm_switches.on("COMMERCIAL_V2"):
            # R4: always a reason pick and a note that says what covers it,
            # for the dialog, the legacy transition path and scripts alike
            from app.services.cm_rules import override_note_refusal
            refusal = override_note_refusal(reason_code, reason, codes=OVERRIDE_REASONS)
            if refusal:
                raise ChangeError(refusal)
            from app.services.cm_rules import DECIDE_ONLY_RULES
            if guard_key in DECIDE_ONLY_RULES:
                raise ChangeError(DECIDE_ONLY_RULES[guard_key])
            reasons = [r for r in await ChangeService._guard_reasons(
                session, change, to_status) if r.key not in DECIDE_ONLY_RULES]
            from app.services.cm_switches import impact_confirm_step
            if (to_status == "in_assessment" and change.impact_confirmed_at is None
                    and not impact_confirm_step(change)):
                # HARD #1 locks the set only at the 'proceed' decision, which
                # also ends 'no proceed meeting': an override of that rule
                # could be approved and still lift nothing (no dead end, R18)
                if guard_key == "no_proceed_meeting":
                    raise ChangeError(
                        "Impacted set is not locked: it locks when the scoping "
                        "meeting decides 'proceed', which also lifts this rule; "
                        "no override lifts this")
                reasons = [r for r in reasons if r.key != "no_proceed_meeting"]
            if guard_key is not None:
                bound = next((r for r in reasons if r.key == guard_key), None)
                if bound is None:
                    raise ChangeError(
                        f"'{rule_label(guard_key)}' does not hold the move to "
                        f"'{to_status}': nothing to override")
            else:
                asked = {d.guard_key for d in change.transition_deviations
                         if d.to_status == to_status
                         and d.status in ("pending", "approved")}
                bound = next((r for r in reasons if r.key not in asked), None)
                if bound is None:
                    raise ChangeError(
                        "Nothing to override: no soft rule holds the move to "
                        f"'{to_status}'" if not reasons else
                        "Every rule that holds this step already has an "
                        "override asked or approved")
            if any(d.to_status == to_status and d.status == "pending"
                   and d.guard_key in (bound.key, None)
                   for d in change.transition_deviations):
                raise ChangeError(
                    f"An override of '{rule_label(bound.key)}' is already pending")
        elif any(d.to_status == to_status and d.status == "pending"
                 for d in change.transition_deviations):
            raise ChangeError("An override for this step is already pending")
        dev = ChangeTransitionDeviation(
            change_id=change.id, to_status=to_status, reason=reason.strip(),
            proposed_by=user_id,
            guard_key=bound.key if bound is not None else None,
            guard_reason=str(bound) if bound is not None else None,
            reason_code=reason_code,
        )
        session.add(dev)
        await session.flush()
        await ChangeService.append_changelog(
            session, change, "deviation_proposed",
            f"Override to '{to_status}' asked"
            + (f": waives '{rule_label(bound.key)}'" if bound is not None else ""),
            user_id, field_name="deviation",
            new_value={"deviation_id": dev.id, "to_status": to_status,
                       "guard_key": dev.guard_key, "reason_code": dev.reason_code},
            notes=reason.strip(),
        )
        await ChangeService._notify_override_deciders(session, change, dev, user_id)
        return dev

    @staticmethod
    async def _notify_override_deciders(session: AsyncSession, change: ChangeRequest,
                                        dev, proposer_id: int) -> None:
        """Decision needed (spec §0 Notifications: immediate, involved people
        only, one per item): the lead as before; with COMMERCIAL_V2 the
        rule's deciders, i.e. the PM department when there is no lead or the
        lead asked (C6 fix 3), Quality for its rules, PM + Management for
        the commercial ones, the internal approvers for an internal Absorb."""
        from app.services.notification_service import NotificationService
        ids = await ChangeService.override_decider_ids(session, change, dev, proposer_id)
        if not ids:
            return
        from app.services.cm_rules import rule_label
        what = (f"waives '{rule_label(dev.guard_key)}'" if dev.guard_key
                else f"to '{dev.to_status}'")
        from app.services.change_plan_service import ChangePlanService
        asker = (await ChangePlanService._user_names(
            session, [proposer_id])).get(proposer_id) or "Someone"
        # an Absorb's note is price talk: the deciders read it in PLM2
        why = ("" if dev.guard_key == "price_open" or not dev.reason
               else f" Why: {dev.reason}")
        await NotificationService.notify_once(
            session, sorted(ids), kind="deviation_pending",
            subject_key=f"dev:{dev.id}",
            title=f"Decision needed: {change.change_number}",
            body=f"{asker} asks for an override ({what}); it needs your OK.{why}",
            link=f"/changes/{change.id}",
        )

    @staticmethod
    async def override_decider_ids(session: AsyncSession, change: ChangeRequest,
                                   dev, proposer_id: Optional[int]) -> set[int]:
        """The people told an override needs their OK (and reminded when it
        is due): the lead as before; with COMMERCIAL_V2 the rule's deciders
        (cm_rules.decider_group). Never the proposer."""
        from app.services import cm_switches
        ids: set[int] = set()
        if not cm_switches.on("COMMERCIAL_V2"):
            if change.lead_id is not None and change.lead_id != proposer_id:
                ids.add(change.lead_id)
        else:
            from app.services.cm_rules import (
                decider_group, RUN, PM_MGMT, QUALITY, APPROVER, rule_label)
            from app.services.change_people import team_owner_ids
            group = decider_group(dev.guard_key, dev.to_status, change.customer_relevant)
            names = {RUN: ("Project Manager",), PM_MGMT: ("Project Manager", "Management"),
                     QUALITY: ("Quality",), APPROVER: ()}[group]
            if group == RUN and change.lead_id is not None and change.lead_id != proposer_id:
                ids.add(change.lead_id)
            elif names:
                dept_ids = [i for (i,) in (await session.execute(
                    select(Department.id).where(Department.name.in_(names),
                                                Department.is_active.is_(True)))).all()]
                # F7: the project team's owner of each deciding department
                ids.update(await team_owner_ids(session, change.project_id, dept_ids,
                                                exclude=(proposer_id,)))
            if group == APPROVER:
                # the same set that may decide (is_internal_approver): the
                # configured approvers, else Project Management members
                ids.update(await ChangeService.internal_approver_ids(session, change))
            ids.discard(proposer_id)
            if group == APPROVER:
                ids.discard(change.raised_by)
        return ids

    @staticmethod
    def transition_deviation_refusal(change: ChangeRequest, dev, user) -> Optional[str]:
        """The rule before C6 (switch COMMERCIAL_V2 off): None when `user`
        may decide the pending deviation `dev`, else why not."""
        if dev.proposed_by == user.id:
            return "Cannot decide your own override (4-eyes rule)"
        if user.effective_role not in ("admin", "engineer"):
            return "Override decisions require an engineer or admin role"
        # Acting as a department drops the lead right like the admin bypass
        # (holds_lead), as for the D1 gates.
        from app.services.change_people import holds_lead
        if (user.effective_role != "admin" and not holds_lead(change, user)
                and dev.proposed_by != change.lead_id):
            return "Only the change lead or an admin may decide this override"
        return None

    @staticmethod
    async def deviation_decide_refusal(session: AsyncSession, change: ChangeRequest,
                                       dev, user) -> Optional[str]:
        """None when `user` may decide the pending override `dev`, else why
        not. One rule for the decide endpoint, the deviation list's
        can_decide and the 'Decide override #n' action.

        C6 (COMMERCIAL_V2): never the proposer; the OK belongs to the rule's
        deciders (cm_rules.decider_group): the lead, a Project Management
        member or an admin by default; a Quality member for implementation
        start, release and validation rules; a Project Management or
        Management member for price rules and Absorb; the internal approver
        for an internal Absorb. Acting as a department drops the personal
        lead and approver rights (C32)."""
        from app.services import cm_switches
        if not cm_switches.on("COMMERCIAL_V2"):
            from app.services.cm_rules import ABSORB_RULE
            if dev.guard_key == ABSORB_RULE:
                # A4-07: never the pre-C6 rule (any engineer) for an Absorb
                return ("Absorb is part of the commercial flow, which is "
                        "switched off (COMMERCIAL_V2): it is not decided now")
            return ChangeService.transition_deviation_refusal(change, dev, user)
        if dev.proposed_by == user.id:
            return "Cannot decide your own override (4-eyes rule)"
        if user.effective_role not in ("admin", "engineer"):
            return "Override decisions require an engineer or admin role"
        from app.services.cm_rules import decider_group, RUN, PM_MGMT, QUALITY
        from app.services.change_people import holds_lead
        group = decider_group(dev.guard_key, dev.to_status, change.customer_relevant)
        if group == RUN:
            if (user.effective_role == "admin" or holds_lead(change, user)
                    or await ChangeService.member_of(session, user, "Project Manager")):
                return None
            return ("Only the change lead, a Project Management member or an "
                    "admin may decide this override")
        if group == PM_MGMT:
            if await ChangeService.member_of(session, user, "Project Manager", "Management"):
                return None
            return ("Only a Project Management or Management member may decide "
                    "this override")
        if group == QUALITY:
            if await ChangeService.member_of(session, user, "Quality"):
                return None
            return "Only a Quality member may decide this override"
        if await ChangeService.is_internal_approver(session, user, change):
            return None
        return "Only the internal approver (never the raiser) may decide this"

    @staticmethod
    async def member_of(session: AsyncSession, user: User, *names: str) -> bool:
        """Member of one of the named departments (acts-as aware, no admin
        shortcut)."""
        from app.services.workflow_service import WorkflowService
        dept_ids = await WorkflowService.effective_department_ids(session, user)
        if not dept_ids:
            return False
        return bool((await session.execute(
            select(func.count()).select_from(Department).where(
                Department.id.in_(dept_ids), Department.name.in_(names),
                Department.is_active.is_(True)))).scalar())

    @staticmethod
    async def real_member_of(session: AsyncSession, user: User, *names: str) -> bool:
        """member_of without a real admin's own department rows (the
        hard3_blind rule of staffed_department_ids and the notices): in a
        small plant's set-up the admin account belongs to every department.
        The change sign-offs and the HARD #8 fallback use it, so an admin
        signs or approves only by acting as the department, which puts the
        department on the record (R25, R37)."""
        from app.services.change_people import hard3_blind
        from app.services.hub_departments import is_hub_account
        # T5 (test 2026-10-26): a hub admin's departments are its AdminPanel
        # department roles (migration 150), real memberships: they count
        # (Christoph, admin + Development, signs 'no geometry change'). Only
        # a local admin account's blanket rows stay blind.
        if hard3_blind(user) and not is_hub_account(user):
            return False
        return await ChangeService.member_of(session, user, *names)

    @staticmethod
    async def override_deciders(session: AsyncSession, change: ChangeRequest,
                                guard_key: Optional[str], to_status: str) -> dict:
        """Who gives the OK on an override of this rule, for the dialog's
        "needs <name>'s OK": {group, lead_name}."""
        from app.services.cm_rules import decider_group, RUN
        group = decider_group(guard_key, to_status, change.customer_relevant)
        lead_name = None
        if group == RUN and change.lead_id is not None:
            from app.services.change_plan_service import ChangePlanService
            lead_name = (await ChangePlanService._user_names(
                session, [change.lead_id])).get(change.lead_id)
        return {"group": group, "lead_name": lead_name}

    @staticmethod
    async def override_cover(session: AsyncSession, change: ChangeRequest,
                             to_status: str) -> tuple[list, list]:
        """(approved overrides that cover the hop, soft rules still uncovered).
        An override covers only its own rule; a row from before the binding
        (guard_key NULL) covers what it always did: everything for its
        target (legacy, in-flight changes)."""
        reasons = await ChangeService._guard_reasons(session, change, to_status)
        if not reasons:
            return [], []
        await ChangeService._load_deviations(session, change)
        approved = [d for d in change.transition_deviations
                    if d.to_status == to_status and d.status == "approved"]
        legacy = next((d for d in approved if d.guard_key is None), None)
        from app.services.cm_rules import DECIDE_ONLY_RULES
        covering: list = []
        uncovered: list = []
        for r in reasons:
            if r.key in DECIDE_ONLY_RULES:
                uncovered.append(r)  # decided, never overridden
                continue
            d = next((d for d in approved if d.guard_key == r.key), None) or legacy
            if d is None and r.key == "assessments_open":
                from app.services.change_routing_service import ChangeRoutingService
                d = ChangeService.carried_assessments_override(
                    change, to_status,
                    await ChangeRoutingService.blocking_waiting(session, change))
            if d is None:
                uncovered.append(r)
            elif d not in covering:
                covering.append(d)
        return covering, uncovered

    @staticmethod
    def _waiting_names(text: Optional[str]) -> set[str]:
        """The department names an 'assessments_open' reason waits on."""
        if not text or "waiting on " not in text:
            return set()
        names = text.split("waiting on ", 1)[1].split(" · ", 1)[0]
        return {n.strip() for n in names.split(",") if n.strip()}

    @staticmethod
    def carried_assessments_override(change: ChangeRequest, to_status: str,
                                     waiting: Optional[list[str]]):
        """A3-08 (R6): an approved override of 'assessments_open' used for
        the move to costing still covers costing -> quoting while the same
        departments are waited on: the same fact needs no second reason and
        no second OK. A changed waiting set needs a new override."""
        if (to_status != "quoting" or change.status != "costing" or not waiting):
            return None
        used = [d for d in change.transition_deviations
                if d.to_status == "costing" and d.guard_key == "assessments_open"
                and d.status == "consumed"]
        if not used:
            return None
        d = max(used, key=lambda d: (d.decided_at or d.proposed_at, d.id))
        return d if ChangeService._waiting_names(d.guard_reason) == set(waiting) else None

    @staticmethod
    async def _load_deviations(session: AsyncSession, change: ChangeRequest) -> None:
        from sqlalchemy import inspect as _inspect
        if "transition_deviations" in _inspect(change).unloaded:
            await session.refresh(change, ["transition_deviations"])

    @staticmethod
    def pending_override(change: ChangeRequest, to_status: str,
                         guard_key: Optional[str]):
        return next((d for d in change.transition_deviations
                     if d.to_status == to_status and d.status == "pending"
                     and d.guard_key in (guard_key, None)), None)

    @staticmethod
    async def decide_transition_deviation(
        session: AsyncSession, change: ChangeRequest, deviation_id: int,
        decision: str, actor: User, *, note: Optional[str] = None,
    ) -> ChangeTransitionDeviation:
        if decision not in ("approved", "rejected"):
            raise ChangeError(f"Invalid deviation decision '{decision}'")
        dev = next((d for d in change.transition_deviations if d.id == deviation_id), None)
        if dev is None:
            raise ChangeError("Override not found")
        if dev.status != "pending":
            raise ChangeError(f"Override #{dev.id} is '{dev.status}', not pending")
        refusal = await ChangeService.deviation_decide_refusal(session, change, dev, actor)
        if refusal:
            raise DeviationDecideForbidden(refusal)
        from app.services import cm_switches
        from app.services.cm_rules import ABSORB_RULE, rule_label
        note = (note or "").strip() or None
        if (decision == "rejected" and note is None
                and cm_switches.on("COMMERCIAL_V2")):
            # R4: the asker reads why, without reopening the change
            raise ChangeError("Say why the override is rejected (the asker is told)")
        if (decision == "approved" and dev.guard_key is None
                and cm_switches.on("COMMERCIAL_V2")):
            # A request from before the binding is bound now, to the rule
            # that holds the hop when it is approved.
            first = await ChangeService._guard(session, change, dev.to_status)
            if first is not None:
                dev.guard_key, dev.guard_reason = first.key, str(first)
        dev.status = decision
        dev.decided_by = actor.id
        dev.decided_at = datetime.utcnow()
        dev.decision_note = note
        absorbed = decision == "approved" and dev.guard_key == ABSORB_RULE
        if (decision == "approved" and dev.guard_key == "price_drop"
                and dev.to_status == "closed"):
            # §7 [R4]: the OK of a lower total after approval (a supplement,
            # a start at risk) closes its open price
            dev.status = "consumed"
            # the version settled: the newest one the customer accepted
            from app.models.change_offer import ChangeOffer as _CO
            settled = (await session.execute(
                select(_CO.id).where(_CO.change_id == change.id,
                                     _CO.status == "accepted")
                .order_by(_CO.version.desc()).limit(1))).scalar_one_or_none()
            await ChangeService._close_price(
                session, change, settled,
                f"Open price closed: the lower total was approved (#{dev.id})",
                actor.id)
        if absorbed:
            # Absorb is not a hop: the approval itself clears the open price
            # (HARD #9's exit), so the override is used up at once.
            dev.status = "consumed"
            change.price_open = False
            await ChangeService._settle_estimate_checks(session, change)
        await session.flush()
        await ChangeService.append_changelog(
            session, change, "deviation_decided",
            f"Override #{dev.id} ({dev.to_status}"
            + (f", waives '{rule_label(dev.guard_key)}'" if dev.guard_key else "")
            + f"): {decision}", actor.id,
            field_name="deviation",
            new_value={"deviation_id": dev.id, "decision": decision,
                       "guard_key": dev.guard_key},
            notes=note,
        )
        if absorbed:
            await ChangeService.append_changelog(
                session, change, "price_absorbed",
                f"Open price absorbed (#{dev.id}): {dev.reason}", actor.id,
                field_name="price_open", old_value=True, new_value=False,
                notes=dev.reason)
            from app.services.scope_change_service import ScopeChangeService
            await ScopeChangeService.on_absorbed(session, change, actor.id)
        if decision == "approved" and dev.to_status == "approved":
            # §7: the OK of a price drop may be the last thing approval waited on
            await ChangeService.try_auto_approve(session, change, actor.id)
        if (cm_switches.on("COMMERCIAL_V2") and dev.proposed_by != actor.id
                and (decision == "rejected" or change.priority == "critical")):
            # The asker hears the answer once (spec §0 Notifications): at
            # once when it is a no (the asker must act) or the change is
            # urgent; an approval otherwise is a badge and a changelog line.
            from app.services.notification_service import NotificationService
            what = (f"Override of '{rule_label(dev.guard_key)}'" if dev.guard_key
                    and dev.guard_key != ABSORB_RULE else
                    "Absorb" if dev.guard_key == ABSORB_RULE else
                    f"Override #{dev.id}")
            await NotificationService.notify_once(
                session, [dev.proposed_by], kind="deviation_decided",
                subject_key=f"dev:{dev.id}:decided",
                title=f"{what} {'approved' if decision == 'approved' else 'rejected'}: "
                      f"{change.change_number}",
                body=note, link=f"/changes/{change.id}")
        return dev

    # ------------------------------------------------------------------
    # HARD #9 exit: Absorb (spec §0, §4, §7)
    # ------------------------------------------------------------------
    @staticmethod
    async def absorb_refusal(session: AsyncSession, change: ChangeRequest,
                             user: User) -> Optional[str]:
        """Who may ask to absorb an open price: Sales (the Sales contact's
        side) and the run team (lead, PM member, admin); for an internal
        change the lead or the run team. None when allowed."""
        from app.services.change_people import holds_lead
        if user.effective_role == "admin" or holds_lead(change, user):
            return None
        if await ChangeService.member_of(session, user, "Project Manager"):
            return None
        if change.customer_relevant and await ChangeService.member_of(
                session, user, "Sales"):
            return None
        return ("Only Sales, the change lead, Project Management or an admin "
                "may ask to absorb an open price")

    @staticmethod
    async def open_price(session: AsyncSession, change: ChangeRequest,
                         text: str, actor_id: int) -> None:
        """Set `price_open` (HARD #9) with its changelog row, also when it
        is open already: every cause of an open price is on the record, so a
        refused scope card closes only a price nothing else opened since
        (ScopeChangeService._maybe_close_price)."""
        was = bool(change.price_open)
        change.price_open = True
        await ChangeService.append_changelog(
            session, change, "price_opened", text, actor_id,
            field_name="price_open", old_value=was, new_value=True)

    @staticmethod
    async def propose_absorb(session: AsyncSession, change: ChangeRequest,
                             reason_code: str, note: str,
                             user: User) -> ChangeTransitionDeviation:
        """Ask to absorb the open price (`price_open`): the money is not
        asked from the customer (or, internal, not re-approved). Needs a
        reason pick + note and the OK of a Project Management or Management
        member (internal: the approver); approving it clears price_open."""
        from app.services import cm_switches
        from app.services.cm_rules import (
            ABSORB_REASONS, ABSORB_RULE, override_note_refusal, says_what)
        if not cm_switches.on("COMMERCIAL_V2"):
            # A4-07: Absorb and its deciders (C6) are COMMERCIAL_V2's
            raise ChangeError("Absorb is part of the commercial flow, which is "
                              "switched off (COMMERCIAL_V2)")
        if not change.price_open:
            raise ChangeError("No price is open on this change: nothing to absorb")
        if change.status in ("cancelled", "rejected", "closed"):
            raise ChangeError(f"The change is {change.status}")
        if reason_code not in ABSORB_REASONS:
            raise ChangeError(
                f"Pick why it is absorbed: one of {', '.join(ABSORB_REASONS)}")
        refusal = override_note_refusal(reason_code, note, codes=ABSORB_REASONS)
        if refusal:
            raise ChangeError(refusal.replace("covers it", "is absorbed and why"))
        if not says_what(note):
            # A4-07 (R8): the expensive choice is said in words that name
            # something (the amount, the part, the mail), not 15 letters
            raise ChangeError(
                f"Say what is absorbed and why in words that name it (the "
                f"amount, the part or the mail): '{note.strip()}' says nothing")
        note = note.strip()
        if any(d.guard_key == ABSORB_RULE and d.status == "pending"
               for d in change.transition_deviations):
            raise ChangeError("An Absorb is already waiting for its OK")
        dev = ChangeTransitionDeviation(
            change_id=change.id, to_status="closed", reason=note,
            proposed_by=user.id, guard_key=ABSORB_RULE,
            guard_reason="Price open", reason_code=reason_code)
        session.add(dev)
        await session.flush()
        await ChangeService.append_changelog(
            session, change, "absorb_proposed",
            f"Absorb of the open price asked ({reason_code})", user.id,
            field_name="deviation",
            new_value={"deviation_id": dev.id, "guard_key": ABSORB_RULE,
                       "reason_code": reason_code},
            notes=note)
        await ChangeService._notify_override_deciders(session, change, dev, user.id)
        return dev

    # ------------------------------------------------------------------
    # HARD rules of the branch (spec §0 #3, #9)
    # ------------------------------------------------------------------
    @staticmethod
    async def solid_hard_refusal(session: AsyncSession, change: ChangeRequest,
                                 to_status: str, *, at_risk: bool = False) -> Optional[str]:
        """The ECR-solid HARD rules no override lifts, in transition() and
        in EarlyStageService.hard_refusal (so no button is offered):
        #3 (RELEASE_V2) a failed check or an open validation issue at
        release, the only exit a concession; #9 (RELEASE_V2) at release the
        PM and Quality sign-offs bound to the latest offer sent; #9
        (COMMERCIAL_V2) no close while a price is open (exits: customer
        acceptance or Absorb)."""
        from app.services import cm_switches
        if to_status == "in_assessment" and change.status == "scoping":
            # HARD #7 (SCOPING_V2): ppap_decision, and the flip's Sales answer
            from app.services.ppap_decision_service import PpapDecisionService
            why = PpapDecisionService.proceed_refusal(change)
            if why:
                return why
        if (to_status == "approved" and change.status == "quoted"
                and change.customer_relevant and cm_switches.on("COMMERCIAL_V2")
                and not at_risk):
            # HARD #4 with C14's binding: the same rule as at release, so an
            # approval never passes on signatures release will refuse (R37)
            signed = await ChangeService.signoff_offer_refusal(
                session, change, before="approval")
            if signed:
                return signed
            # HARD #4: the customer's yes is to the current offer (spec §7:
            # a newer version sent while quoted is answered again)
            latest = await ChangeService.latest_sent_offer(session, change)
            if (latest is not None and change.accepted_offer_id is not None
                    and latest.kind != "supplement"
                    and latest.id != change.accepted_offer_id):
                return (f"The customer's yes is to an older version, not to "
                        f"v{latest.version}, the latest sent: record the "
                        f"customer's answer to v{latest.version}")
        if to_status == "released" and cm_switches.on("RELEASE_V2"):
            from app.services.validation_service import ValidationService
            from app.services.validation_issue_service import ValidationIssueService
            failed, _ = await ValidationService.release_parts(session, change)
            if failed:
                return failed
            issues = await ValidationIssueService.release_blocker(session, change)
            if issues:
                return (f"{issues}: fix and close them, or a concession "
                        "(Quality); no override releases past them")
            signed = await ChangeService.signoff_offer_refusal(session, change)
            if signed:
                return signed
        if to_status == "released":
            # P2-6 (Christoph 2026-11-02): the customer confirms what was
            # assumed for them before the change is released
            assumed = await ChangeService.customer_assumption_refusal(session, change)
            if assumed:
                return assumed
        if (to_status == "closed" and change.price_open
                and cm_switches.on("COMMERCIAL_V2")):
            if not change.customer_relevant:
                # A4-09 (R37): an internal Absorb is the approver's
                who = await ChangeService.internal_approver_text(session, change)
                return ("A cost is still open: Absorb it with a reason; the "
                        f"internal approver ({who}) decides it, never the raiser")
            return ("A price is still open: the customer accepts the offer or "
                    "supplement, or the money is absorbed (Absorb, with the OK "
                    "of Project Management or Management)")
        return None

    @staticmethod
    async def open_assumptions(session: AsyncSession,
                               change: ChangeRequest) -> dict[str, list[str]]:
        """P2-6 (Christoph 2026-11-02): the Assumed answers nobody confirmed
        yet, in words ("0.1 mm: Which rib height tolerance does the gauge
        need? (confirms: Karl Limburg, due 5 Nov 2026)"), split into
        'customer' (answer_from customer: holds the release) and 'other'
        (our team, a supplier: a warning only)."""
        from sqlalchemy import inspect as _inspect
        if "concerns" in _inspect(change).unloaded:
            await session.refresh(change, ["concerns"])
        rows = [q for q in change.concerns
                if q.answer_kind == "assumed" and q.confirmed_at is None
                and q.retracted_at is None]
        # 2026-11-08: a closed question keeps its Assumed answer (the asker
        # answers and closes in one step); the confirm item stays open, as
        # the offer already reads it (offer_service).
        out: dict[str, list[str]] = {"customer": [], "other": []}
        if not rows:
            return out
        from app.core.display import fmt_date
        from app.models.entities import User
        ids = {q.confirm_by_id for q in rows if q.confirm_by_id is not None}
        names = dict((await session.execute(
            select(User.id, User.full_name).where(User.id.in_(ids))))
            .all()) if ids else {}
        for q in sorted(rows, key=lambda r: r.id):
            value = " ".join(x for x in (q.assumed_value, q.assumed_unit) if x)
            text = (q.note or "").strip()
            head = f"{value}: {text}" if value and text else (value or text or f"#{q.id}")
            who = names.get(q.confirm_by_id) or (
                "the Sales contact" if q.answer_from == "customer" else "the asker")
            due = f", due {fmt_date(q.confirm_due)}" if q.confirm_due else ""
            line = f"{head} (confirms: {who}{due})"
            out["customer" if q.answer_from == "customer" else "other"].append(line)
        return out

    @staticmethod
    async def customer_assumption_refusal(session: AsyncSession,
                                          change: ChangeRequest) -> Optional[str]:
        """P2-6 (HARD at release, switch ASSUMED_CUSTOMER_BLOCKS_RELEASE):
        an Assumed customer answer still unconfirmed, named with who
        confirms it. None when there is none."""
        from app.services import cm_switches
        if not cm_switches.ASSUMED_CUSTOMER_BLOCKS_RELEASE:
            return None
        lines = (await ChangeService.open_assumptions(session, change))["customer"]
        if not lines:
            return None
        n = len(lines)
        return (f"{n} assumed customer answer{'s' if n != 1 else ''} not confirmed "
                f"yet: {'; '.join(lines)}. The confirmer records the customer's "
                "answer on the question first; no override releases past it")

    @staticmethod
    async def latest_sent_offer(session: AsyncSession, change: ChangeRequest):
        from app.models.change_offer import ChangeOffer
        return (await session.execute(
            select(ChangeOffer).where(ChangeOffer.change_id == change.id,
                                      ChangeOffer.sent_at.isnot(None))
            .order_by(ChangeOffer.version.desc()).limit(1))).scalar_one_or_none()

    @staticmethod
    def signoff_target(offers):
        """The version a signature must cover (A4-02), one notion for the
        approval, the re-sign, release (HARD #9), the sign button and My
        Tasks: the latest sent version the customer has not declined and no
        newer one replaced; a supplement still out after an accepted version
        is not it until the customer's yes (the re-sign follows the yes).
        `offers` are the change's versions (any order); None: nothing sent."""
        sent = sorted((o for o in offers if o.sent_at is not None),
                      key=lambda o: -o.version)
        for i, o in enumerate(sent):
            if o.status in ("declined", "superseded"):
                continue
            if (getattr(o, "kind", None) == "supplement" and o.status == "sent"
                    and any(ChangeService.was_accepted(p) for p in sent[i + 1:])):
                continue
            return o
        return None

    @staticmethod
    async def signoff_offer(session: AsyncSession, change: ChangeRequest):
        """signoff_target for one change (one query)."""
        from app.models.change_offer import ChangeOffer
        return ChangeService.signoff_target((await session.execute(
            select(ChangeOffer).where(ChangeOffer.change_id == change.id,
                                      ChangeOffer.sent_at.isnot(None)))).scalars().all())

    @staticmethod
    async def signoff_sides_missing(session: AsyncSession, change: ChangeRequest,
                                    latest=_UNSET) -> tuple[list[str], Optional[object]]:
        """(sides 'pm'/'quality' whose sign-off is missing or given on an
        older offer than the one it must cover (signoff_target), that
        offer). One rule for approval
        (HARD #4) and release (HARD #9): a signature counts for the offer it
        was given on; Quality's also for a later version with the same
        technical content (spec §7). Without a sent offer (internal, mother
        plant, legacy) only a missing signature counts."""
        if latest is _UNSET:      # a list may pass the offer it batched
            latest = (await ChangeService.signoff_offer(session, change)
                      if change.customer_relevant else None)
        sides = [side for side, by, oid in (
            ("pm", change.pm_signed_by, change.pm_signed_offer_id),
            ("quality", change.quality_signed_by, change.quality_signed_offer_id))
            if by is None or (latest is not None and oid != latest.id)]
        sides = [s for s in sides if s in cm_switches.signoff_sides()]
        if ("quality" in sides and change.quality_signed_by is not None
                and latest is not None and change.quality_signed_offer_id is not None
                and await ChangeService._same_technical_offer(
                    session, change.quality_signed_offer_id, latest)):
            # spec §7: PM signs every newer offer; Quality only when what it
            # signed technically changed (quote plan or impacted parts, a part
            # index included: snapshot_diff), not for a price-only version
            sides.remove("quality")
        return sides, latest

    @staticmethod
    def resign_sides(change: ChangeRequest, sides: list[str], latest) -> list[str]:
        """C14 after approval (approved, in_implementation): which owed sides
        are a sign-off to give now. A re-sign once the customer accepted the
        newer offer or supplement; after a start at risk (§7a) both sides at
        once. `latest` is the version the signature must cover
        (signoff_target, A4-02): a declined supplement or one still out is
        never it, so a declined one owes nothing. One rule for My Tasks and
        the cockpit's sign button (R5)."""
        sar = change.start_at_risk_approved_at is not None
        out = []
        for side in sides:
            signed = change.pm_signed_by if side == "pm" else change.quality_signed_by
            if not sar and signed is None:
                continue      # before validation only a re-sign is owed
            if not sar and getattr(latest, "status", None) != "accepted":
                continue      # a supplement still out: signed once accepted
            out.append(side)
        return out

    @staticmethod
    async def _same_technical_offer(session: AsyncSession, signed_offer_id: int,
                                    latest) -> bool:
        """Do the offer Quality signed and the latest one show the same
        technical content (offer_service.snapshot_diff empty)? A version
        without a frozen snapshot is never assumed to be the same."""
        from app.models.change_offer import ChangeOffer
        from app.services.offer_service import SNAPSHOT_KEY, snapshot_diff
        signed = await session.get(ChangeOffer, signed_offer_id)
        before = (signed.data or {}).get(SNAPSHOT_KEY) if signed is not None else None
        after = (latest.data or {}).get(SNAPSHOT_KEY)
        if not isinstance(before, dict) or not isinstance(after, dict):
            return False
        return not snapshot_diff(before, after)

    @staticmethod
    async def signoff_offer_refusal(session: AsyncSession, change: ChangeRequest,
                                    before: str = "release") -> Optional[str]:
        """HARD #9 at release (and HARD #4 at approval): the PM and Quality
        sign-offs are for the latest offer sent; with no offer sent, both
        must at least be there (§7a). Customer changes that went through
        an approval only (internal, mother-plant and engineering-review
        changes have no sign-offs)."""
        from app.services import mother_plants as mp
        if (not change.customer_relevant or mp.is_mother_plant(change)
                or getattr(change, "origin", None) == "engineering_review"):
            return None
        sides, latest = await ChangeService.signoff_sides_missing(session, change)
        if not sides:
            return None
        names = {"pm": "PM", "quality": "Quality"}
        if latest is None:
            # no offer sent (start at risk, legacy): the signatures must
            # still be there (§7a binds them to the costing at approval)
            return (f"{' and '.join(names[s] for s in sides)} sign-off missing: "
                    f"sign it before {before}")
        return (f"{' and '.join(names[s] for s in sides)} sign-off missing for "
                f"offer v{latest.version}, the latest sent: sign it for "
                f"v{latest.version} before {before}")

    # ------------------------------------------------------------------
    # HARD #8: internal approvers (P9)
    # ------------------------------------------------------------------
    @staticmethod
    async def internal_approver_users(session: AsyncSession) -> list[User]:
        """The configured engineering approvers who are active users here
        (settings.internal_approvers, usernames or e-mails)."""
        from app.core.config import get_settings
        wanted = {x.strip().lower() for x in (get_settings().internal_approvers or "").split(",")
                  if x.strip()}
        if not wanted:
            return []
        users = (await session.execute(
            select(User).where(User.is_active.is_(True),
                               (func.lower(User.username).in_(wanted))
                               | (func.lower(User.email).in_(wanted))))).scalars().all()
        return list(users)

    @staticmethod
    async def change_approvers(session: AsyncSession,
                               change: Optional[ChangeRequest]) -> list[User]:
        """The configured approvers who may approve THIS change: active here
        and not its raiser. Empty = the fallback rule decides (a Project
        Manager member or an admin), so a change raised by the only
        configured approver never stalls (R18)."""
        approvers = await ChangeService._writers(
            session, await ChangeService.internal_approver_users(session))
        if change is None:
            return approvers
        return [u for u in approvers if u.id != change.raised_by]

    @staticmethod
    async def _writers(session: AsyncSession, users: list[User]) -> list[User]:
        """The users who can write here (R24): an admin, or anyone with an
        active PLM department (auth.py _local_role). A read-only account is
        never a configured approver or an acting lead, so the fallback rule
        decides instead of a task nobody may do. The stored role is not
        trusted: an engineer whose departments were all removed or retired
        keeps role 'engineer' until the next login and still writes nothing
        then; a stored viewer given a department since writes from the next
        login on. One query."""
        others = [u.id for u in users if u.role != "admin"]
        if not others:
            return users
        from app.models.workflow import UserDepartment
        placed = set((await session.execute(
            select(UserDepartment.user_id)
            .join(Department, Department.id == UserDepartment.department_id)
            .where(UserDepartment.user_id.in_(others),
                   Department.is_active.is_(True)))).scalars().all())
        return [u for u in users if u.role == "admin" or u.id in placed]

    @staticmethod
    async def internal_approver_ids(session: AsyncSession,
                                    change: ChangeRequest) -> set[int]:
        """Who to tell when the internal approver's OK is needed: the
        approvers of this change, else the Project Manager members of its
        organisation (the fallback deciders). Never the raiser."""
        approvers = await ChangeService.change_approvers(session, change)
        if approvers:
            ids = {u.id for u in approvers}
        else:
            from app.services.change_people import department_members_of_change_org
            dept_ids = [i for (i,) in (await session.execute(
                select(Department.id).where(Department.name == "Project Manager",
                                            Department.is_active.is_(True)))).all()]
            # real members (R37): an admin account approves only acting as
            # Project Management (is_internal_approver), so it is not told
            ids = set(await department_members_of_change_org(
                session, change, dept_ids, real_only=True))
        ids.discard(change.raised_by)
        return ids

    @staticmethod
    async def internal_approver_text(session: AsyncSession,
                                     change: ChangeRequest) -> str:
        """The owner of HARD #8 in words, for the why-blocked row and the
        approval card: the approvers' names, else the fallback rule."""
        approvers = await ChangeService.change_approvers(session, change)
        if approvers:
            return ", ".join(u.full_name or u.username for u in approvers)
        return "a Project Management member"

    @staticmethod
    async def is_internal_approver(session: AsyncSession, user: User,
                                   change: Optional[ChangeRequest] = None) -> bool:
        """HARD #8 (P9): an engineering approver (settings.internal_approvers),
        never the change's raiser, never while acting as a department. With
        no configured approver for this change (none active here, or the
        only one raised it), a Project Manager member stands in, still never
        the raiser: a real member, or an admin acting as Project Management
        (its own department rows do not count: real_member_of, R25). DECIDED
        BY CLAUDE until Christoph names the deputy (P9)."""
        from app.services.change_people import is_acting
        if user.effective_role == "viewer":
            return False      # read-only: the POST would refuse it (R24)
        if change is not None and change.raised_by == user.id:
            return False
        approvers = await ChangeService.change_approvers(session, change)
        if approvers:
            return not is_acting(user) and any(u.id == user.id for u in approvers)
        return await ChangeService.real_member_of(session, user, "Project Manager")

    @staticmethod
    async def create_change(
        session: AsyncSession, *, project_id: int, title: str, change_type: str,
        raised_by: int, reason: Optional[str] = None, description: Optional[str] = None,
        priority: str = "medium", lead_id: Optional[int] = None,
        data_classification: str = "confidential",
        customer_relevant: Optional[bool] = None,
        origin: Optional[str] = None,
        mother_plant_name: Optional[str] = None,
        mother_plant_ref: Optional[str] = None,
        mother_plant_sop=None,
        sales_owner_id: Optional[int] = None,
    ) -> ChangeRequest:
        from app.services import mother_plants as mp
        if change_type not in CHANGE_TYPES:
            raise ChangeError(f"Invalid change_type '{change_type}'")
        if origin is not None and origin not in mp.ORIGINS:
            raise ChangeError(
                f"Invalid origin '{origin}' - one of {', '.join(mp.ORIGINS)}")
        if lead_id is None:
            # Standard PM: the project's Project Manager responsible is the
            # default lead of every new change on it, when nobody named an
            # explicit one.
            from app.services.project_team_service import ProjectTeamService
            lead_id = await ProjectTeamService.responsible_user_id(
                session, project_id, "Project Manager")
        if origin == mp.MOTHER_PLANT:
            # The mother plant sold it: never customer relevant here (no quote
            # deadline, no offer).
            if customer_relevant:
                name = mp.plant_name(mother_plant_name or mp.DEFAULT_MOTHER_PLANT)
                raise ChangeError(
                    f"A change from {name} is not customer relevant "
                    f"here: {name} handles the customer")
            from app.services.mother_plant_service import MotherPlantService
            mother_plant_name, mother_plant_ref, mother_plant_sop = \
                MotherPlantService.check_capture(
                    mother_plant_name, mother_plant_ref, mother_plant_sop)
            customer_relevant = False
        else:
            # customer / internal mirror the flag (the flag stays the rule
            # the flow reads; origin says where the change came from).
            origin = "customer" if customer_relevant else "internal"
        number = await ChangeService.generate_change_number(session)
        change = ChangeRequest(
            change_number=number, project_id=project_id, title=title,
            change_type=change_type, reason=reason, description=description,
            priority=priority, lead_id=lead_id, raised_by=raised_by,
            data_classification=data_classification, status="captured",
        )
        if customer_relevant is not None:
            change.customer_relevant = customer_relevant
        change.origin = origin
        # C10: the named Sales contact of a customer change: the one the
        # caller passes (a follow-up change keeps its parent's), else the
        # project's Sales responsible, else its backup (migration 152).
        change.sales_owner_id = await ChangeService.default_sales_owner_id(
            session, project_id, bool(customer_relevant), origin, sales_owner_id)
        if origin == mp.MOTHER_PLANT:
            change.mother_plant_name = mother_plant_name
            change.mother_plant_ref = mother_plant_ref
            change.mother_plant_sop = mother_plant_sop
        session.add(change)
        await session.flush()
        # Only the release gate is seeded up front. Feasibility is answered by
        # the scoping meeting decision; budget by the costing path split
        # (customer quote acceptance / internal cost approval).
        session.add(ChangeGate(change_id=change.id, gate_key="release"))
        await session.flush()
        await ChangeService.append_changelog(
            session, change, "created", f"Change {number} created", raised_by,
        )
        if change.priority == "critical":
            await ChangeService.notify_urgent(session, change, raised_by)
        logger.info(f"Created change {number} in project {project_id}")
        return change

    @staticmethod
    async def notify_urgent(session: AsyncSession, change: ChangeRequest,
                            actor_id: int) -> int:
        """T15 (test 2026-10-26): an urgent change is told at once to the
        Sales contact and the project team's PM (else its backup, else the
        PM members), once per change; never the actor."""
        from app.services.change_people import team_owner_ids
        from app.services.notification_service import NotificationService
        pm = [d for (d,) in (await session.execute(select(Department.id).where(
            Department.name == "Project Manager", Department.is_active.is_(True)))).all()]
        ids = set(await team_owner_ids(session, change.project_id, pm, exclude=(actor_id,)))
        if change.sales_owner_id not in (None, actor_id):
            ids.add(change.sales_owner_id)
        if change.lead_id not in (None, actor_id):
            ids.add(change.lead_id)
        need = (f", need-by {change.release_due_date:%d %b}"
                if change.release_due_date else "")
        return await NotificationService.notify_once(
            session, sorted(ids), kind="task_new", subject_key=f"chg:{change.id}:urgent",
            title=f"Urgent change: {change.change_number}"[:200],
            body=f"'{change.title}'{need}" + (f": {change.urgent_reason}"
                                              if getattr(change, "urgent_reason", None) else "."),
            link=f"/changes/{change.id}", include_read=True)

    @staticmethod
    async def owing_change_ids(session: AsyncSession, user: User,
                               changes: list) -> set:
        """C10 "Mine": the changes where one of the caller's (effective)
        departments owes work: an open R/A assessment, or a cost input it
        has not finalized. Uses the assessments loaded with the changes (no
        query per change)."""
        from app.services import early_costing
        from app.services.workflow_service import WorkflowService
        dept_ids = set(await WorkflowService.effective_department_ids(session, user))
        if not dept_ids:
            return set()
        out = set()
        for c in changes:
            if c.status in ("released", "closed", "cancelled", "rejected"):
                continue
            if any(a.department_id in dept_ids and a.rasic_letter in BLOCKING_LETTERS
                   and a.effective_status == "active" for a in c.assessments):
                out.add(c.id)
            elif (c.status in ("in_assessment", "costing")
                  and dept_ids & set(early_costing.state(c)["pending"])):
                out.add(c.id)
        return out

    @staticmethod
    async def default_sales_owner_id(
        session: AsyncSession, project_id: Optional[int], customer_relevant: bool,
        origin: Optional[str], preferred: Optional[int] = None,
    ) -> Optional[int]:
        """C10: who owns the customer side. None on an internal or
        mother-plant change; else `preferred` (a follow-up change keeps its
        parent's contact), else the project's Sales responsible, else its
        named backup (project team; Christoph 2026-10-26: Project Management
        captures, the project's Sales is the customer contact), else None
        (Project Management picks a Sales member; Sales tasks meanwhile go to
        all of Sales without a name)."""
        from app.services import mother_plants as mp
        if not customer_relevant or origin == mp.MOTHER_PLANT:
            return None
        if preferred is not None:
            return preferred
        from app.services.project_team_service import ProjectTeamService
        return await ProjectTeamService.responsible_user_id(
            session, project_id, "Sales", backup=True)

    @staticmethod
    async def get_change(
        session: AsyncSession, change_id: int, viewer: Optional[User] = None,
    ) -> Optional[ChangeRequest]:
        q = _org_scope(select(ChangeRequest).where(ChangeRequest.id == change_id), viewer)
        result = await session.execute(q)
        return result.scalar_one_or_none()

    @staticmethod
    async def list_changes(
        session: AsyncSession, *, viewer: Optional[User] = None,
        project_id: Optional[int] = None,
        status: Optional[str] = None, change_type: Optional[str] = None,
        lead_id: Optional[int] = None,
    ) -> List[ChangeRequest]:
        q = select(ChangeRequest)
        q = _org_scope(q, viewer)
        if project_id is not None:
            q = q.where(ChangeRequest.project_id == project_id)
        if status is not None:
            q = q.where(ChangeRequest.status == status)
        if change_type is not None:
            q = q.where(ChangeRequest.change_type == change_type)
        if lead_id is not None:
            q = q.where(ChangeRequest.lead_id == lead_id)
        q = q.order_by(ChangeRequest.id.desc())
        result = await session.execute(q)
        return result.scalars().all()

    @staticmethod
    async def deadline_state(session: AsyncSession, change: ChangeRequest) -> str | None:
        """Computed on_track/at_risk/overdue for the phase's ACTIVE deadline:
        the Sales-set quote deadline (required_by_date) until the change is
        quoted, the release deadline (release_due_date) once one is set at
        acceptance / internal approval. None when nothing is active (terminal
        statuses, internal changes before approval, quoted changes waiting on
        the customer). 'waiting' when a deadline is active but the offer is
        out and the customer has not decided (due_rules.waits_on_customer,
        Christoph 2026-12-11): never at risk or overdue, the clock stops."""
        kind = change.active_deadline
        if kind is None:
            return None
        from app.services.due_rules import waits_on_customer
        if waits_on_customer(change):
            return "waiting"
        due = change.release_due_date if kind == "release" else change.required_by_date
        from sqlalchemy.orm import selectinload
        from app.models.workflow import WfInstance, WfTemplate
        from app.services.workflow_service import DEFAULT_TASK_DUE_DAYS

        now = datetime.utcnow()
        if due < now:
            return "overdue"
        insts = (await session.execute(
            select(WfInstance).where(WfInstance.status == "active").where(
                (WfInstance.change_id == change.id)
                | WfInstance.part_revision_id.in_(
                    select(PartRevision.id).where(
                        PartRevision.originating_change_id == change.id))
            ).options(selectinload(WfInstance.template).selectinload(WfTemplate.stages))
        )).scalars().all()
        needed = 0
        for inst in insts:
            max_stage = max((s.stage_order for s in inst.template.stages), default=inst.current_stage_order)
            needed = max(needed, (max_stage - inst.current_stage_order + 1) * DEFAULT_TASK_DUE_DAYS)
        days_left = (due - now).days
        return "at_risk" if needed > days_left else "on_track"

    @staticmethod
    async def lead_escalations(session: AsyncSession, user_id: int,
                               viewer: Optional[User] = None) -> list[dict]:
        """The "Overdue" group of the lead's changes; for a Project
        Management member (viewer) also the changes without a lead who can
        act (leadless_ids: none, inactive or read-only), which escalate to
        Project Management (A6-03, R18, R21)."""
        from app.models.workflow import Department, WfInstance, WfInstanceTask, WfStep

        now = datetime.utcnow()
        changes = list((await session.execute(
            select(ChangeRequest).where(
                ChangeRequest.lead_id == user_id,
                ChangeRequest.status.not_in(TERMINAL_STATUSES)))).scalars().all())
        if viewer is not None and await ChangeService.member_of(
                session, viewer, "Project Manager"):
            others = (await session.execute(_org_scope(select(ChangeRequest).where(
                ChangeRequest.status.not_in(TERMINAL_STATUSES),
                ChangeRequest.lead_id.is_(None) | (ChangeRequest.lead_id != user_id)),
                viewer))).scalars().all()
            idle = await ChangeService.leadless_ids(session, list(others))
            changes += [c for c in others if c.id in idle]
        if not changes:
            return []
        # One escalation rule (spec §0): an item reaches the lead's
        # "Overdue" group at due + 1 working day (ASSESSMENT_V2), by the
        # sweep's own test (SQL keeps what is past due, `escalated` decides).
        from app.services.notification_sweep import escalated
        cutoff = now
        by_id = {c.id: c for c in changes}
        out: list[dict] = []

        assessment_rows = (await session.execute(
            select(ChangeAssessment, Department.name)
            .join(Department, Department.id == ChangeAssessment.department_id)
            .where(ChangeAssessment.change_id.in_(by_id.keys()),
                   ChangeAssessment.status == "active",
                   ChangeAssessment.wf_instance_task_id.is_(None),
                   ChangeAssessment.due_date.is_not(None),
                   ChangeAssessment.due_date < cutoff))).all()
        for a, dept_name in assessment_rows:
            if not escalated(a.due_date, now):
                continue
            c = by_id[a.change_id]
            out.append({
                "kind": "assessment", "change_id": c.id,
                "change_number": c.change_number, "change_title": c.title,
                "label": dept_name, "owner_id": a.owner_id,
                "owner_name": a.owner_name,
                "due_date": a.due_date.isoformat(),
                "days_overdue": (now - a.due_date).days,
            })

        task_rows = (await session.execute(
            select(WfInstanceTask, WfStep.step_name, PartRevision.originating_change_id)
            .join(WfInstance, WfInstance.id == WfInstanceTask.instance_id)
            .join(PartRevision, PartRevision.id == WfInstance.part_revision_id)
            .join(WfStep, WfStep.id == WfInstanceTask.step_id)
            .where(PartRevision.originating_change_id.in_(by_id.keys()),
                   WfInstance.status == "active",
                   WfInstanceTask.status == "active",
                   WfInstanceTask.is_actionable == True,  # noqa: E712
                   WfInstanceTask.due_date.is_not(None),
                   WfInstanceTask.due_date < cutoff))).all()
        seen_task_ids: set[int] = set()
        for t, step_name, change_id in task_rows:
            if not escalated(t.due_date, now):
                continue
            seen_task_ids.add(t.id)
            c = by_id[change_id]
            out.append({
                "kind": "wf_task", "change_id": c.id,
                "change_number": c.change_number, "change_title": c.title,
                "label": step_name, "owner_id": t.owner_id,
                "owner_name": t.owner_name,
                "due_date": t.due_date.isoformat(),
                "days_overdue": (now - t.due_date).days,
            })

        # Change-scoped instances attach to a change directly (no part
        # revision, step_id may be null): roll their overdue tasks up too.
        change_task_rows = (await session.execute(
            select(WfInstanceTask, Department.name, WfInstance.change_id)
            .join(WfInstance, WfInstance.id == WfInstanceTask.instance_id)
            .join(Department, Department.id == WfInstanceTask.department_id)
            .where(WfInstance.change_id.in_(by_id.keys()),
                   WfInstance.status == "active",
                   WfInstanceTask.status == "active",
                   WfInstanceTask.is_actionable == True,  # noqa: E712
                   WfInstanceTask.due_date.is_not(None),
                   WfInstanceTask.due_date < cutoff))).all()
        for t, dept_name, change_id in change_task_rows:
            if t.id in seen_task_ids or not escalated(t.due_date, now):
                continue
            seen_task_ids.add(t.id)
            c = by_id[change_id]
            out.append({
                "kind": "wf_task", "change_id": c.id,
                "change_number": c.change_number, "change_title": c.title,
                "label": dept_name, "owner_id": t.owner_id,
                "owner_name": t.owner_name,
                "due_date": t.due_date.isoformat(),
                "days_overdue": (now - t.due_date).days,
            })

        # The computed rows under the same rule (owed_items): costing input,
        # sign-offs, the internal approval, overrides past due + 1 wd.
        from app.services.owed_items import late_items, owed_items
        for i in late_items(await owed_items(session, changes, now,
                                             with_owners=False), now):
            c = i["change"]
            out.append({
                "kind": i["kind"], "change_id": c.id,
                "change_number": c.change_number, "change_title": c.title,
                "label": i["label"], "owner_id": None, "owner_name": i["owner"],
                "due_date": i["due"].isoformat(),
                "days_overdue": (now - i["due"]).days,
            })

        # Active-phase deadlines at risk or already overdue (quote deadline
        # pre-quote, release deadline once acceptance/approval set one).
        for c in changes:
            kind = c.active_deadline
            if kind is None:
                continue
            due = c.release_due_date if kind == "release" else c.required_by_date
            state = await ChangeService.deadline_state(session, c)
            if state not in ("at_risk", "overdue"):
                continue
            days_overdue = (now - due).days if state == "overdue" \
                else -(due - now).days
            out.append({
                "kind": "deadline", "change_id": c.id,
                "change_number": c.change_number, "change_title": c.title,
                # label mirrors the other escalation kinds so existing
                # renderers (EscalationsCard) show something meaningful.
                "label": f"{'Release' if kind == 'release' else 'Quote'} due "
                         f"{due.date().isoformat()}",
                # key kept for EscalationsCard compatibility; value is the
                # active deadline's date, whichever kind that is.
                "required_by_date": due.isoformat(),
                # A6-08: which deadline (quote or release), for the card
                "deadline_kind": kind,
                "state": state,
                # negative for at_risk (days until deadline) so the shared
                # days_overdue sort ranks true overdues above at-risk rows.
                "days_overdue": days_overdue,
            })

        out.sort(key=lambda r: r["days_overdue"], reverse=True)
        return out

    @staticmethod
    async def implementation_progress(session: AsyncSession,
                                      change: ChangeRequest, viewer=None) -> dict:
        """Per impacted item: revision, check workflow, 3D evidence. With a
        viewer, may_sign_no_geometry says whether the viewer may sign 'no
        geometry change' on it (the endpoint's own rule; False without one)."""
        from app.models.part import RevisionFile
        from app.models.workflow import WfInstance, WfStage

        items = []
        for item in change.impacted_items:
            part = await session.get(Part, item.part_id)
            entry = {
                "item_id": item.id,
                "part_id": item.part_id,
                "part_number": part.part_number if part else None,
                "part_name": part.name if part else None,
                "item_category": part.item_category if part else None,
                "is_lead": item.is_lead,
                "revision_id": item.resulting_revision_id,
                "revision_name": None,
                "instance_id": None,
                "instance_status": None,
                "current_stage_order": None,
                "total_stages": None,
                "has_cad_file": False,
                "no_geometry_change": False,
                "may_sign_no_geometry": False,
                "ready": False,
                # Who still owes a task in the revision's check workflow:
                # the departments (with the task owner, when one accepted
                # it) of the open actionable tasks of its current stage.
                "waiting_on": [],
                "waiting_on_detail": [],
            }
            if item.resulting_revision_id is not None:
                rev = await session.get(PartRevision, item.resulting_revision_id)
                if rev is not None:
                    entry["revision_name"] = rev.revision_name
                    entry["no_geometry_change"] = bool(rev.no_geometry_change)
                    if viewer is not None and not rev.no_geometry_change:
                        from app.services.workflow_service import WorkflowService
                        entry["may_sign_no_geometry"] = \
                            await WorkflowService.may_sign_no_geometry(session, rev, viewer)
                n_files = (await session.execute(
                    select(func.count()).select_from(RevisionFile).where(
                        RevisionFile.revision_id == item.resulting_revision_id,
                        RevisionFile.file_type == "cad",
                        RevisionFile.is_deleted == False,  # noqa: E712
                    ))).scalar()
                entry["has_cad_file"] = bool(n_files)
                inst = (await session.execute(
                    select(WfInstance)
                    .where(WfInstance.part_revision_id == item.resulting_revision_id)
                    .order_by(WfInstance.id.desc()).limit(1)
                )).scalar_one_or_none()
                if inst is not None:
                    entry["instance_id"] = inst.id
                    entry["instance_status"] = inst.status
                    entry["current_stage_order"] = inst.current_stage_order
                    entry["total_stages"] = (await session.execute(
                        select(func.count()).select_from(WfStage).where(
                            WfStage.template_id == inst.template_id))).scalar()
                    entry["ready"] = inst.status == "completed"
                    if inst.status == "active":
                        from app.models.workflow import WfInstanceTask
                        open_tasks = (await session.execute(
                            select(WfInstanceTask).where(
                                WfInstanceTask.instance_id == inst.id,
                                WfInstanceTask.stage_order == inst.current_stage_order,
                                WfInstanceTask.is_actionable.is_(True),
                                WfInstanceTask.status.in_(("pending", "active")))
                            .order_by(WfInstanceTask.id))).scalars().all()
                        dept_names = dict((await session.execute(
                            select(Department.id, Department.name).where(
                                Department.id.in_({t.department_id for t in open_tasks}
                                                  or {0})))).all())
                        for t in open_tasks:
                            name = dept_names.get(t.department_id) or f"Department {t.department_id}"
                            if name not in entry["waiting_on"]:
                                entry["waiting_on"].append(name)
                            entry["waiting_on_detail"].append({
                                "task_id": t.id, "department_id": t.department_id,
                                "department_name": name,
                                "owner_id": t.owner_id,
                                "owner_name": t.owner_name if t.owner_id else None,
                            })
            items.append(entry)
        return {
            "ready_to_go": bool(items) and all(e["ready"] for e in items),
            "items": items,
        }

    @staticmethod
    async def kickoff_missing(
        session: AsyncSession, change: ChangeRequest,
    ) -> list[str]:
        """The unmet parts of a complete capture, in the order the message
        lists them. Single source of truth for the kickoff gate — the ->
        scoping guard and the my-tasks 'kickoff' row both read it, so the
        checklist the user sees is the checklist that blocks them."""
        missing = []
        if not (change.description or "").strip():
            missing.append("description")
        from app.services import capture_rules
        extra = await capture_rules.missing(session, change)
        att_count = (await session.execute(
            select(func.count()).select_from(ChangeAttachment).where(
                ChangeAttachment.change_id == change.id))).scalar() or 0
        # §2 (SCOPING_V2): a customer change needs the customer's own file
        # ("customer file" in extra), any attachment is not enough
        if att_count == 0 and "customer file" not in extra:
            missing.append("at least one attachment")
        # Internal changes have no quote deadline in the two-phase model, and
        # a mother-plant change has no quote at all.
        from app.services import mother_plants as mp
        if (change.customer_relevant and not mp.is_mother_plant(change)
                and change.required_by_date is None):
            missing.append("quote deadline")
        # Somebody has to own what is handed over (spec §16 P1-5).
        if change.lead_id is None:
            missing.append("change lead")
        # §2: customer file, internal problem and target, urgent need-by
        return missing + [m for m in extra if m not in missing]

    #: The D1 sheet's questions, as the D1 tab labels them.
    GATE_LABELS = {"feasibility": "Feasible?", "budget": "Budget checked?",
                   "release": "Technical release?"}
    GATE_DECISION_LABELS = {"no": "No", "na": "n/a", None: "not decided"}

    @staticmethod
    def gate_message(gate_key: str, decision: Optional[str]) -> str:
        label = ChangeService.GATE_LABELS.get(gate_key, gate_key)
        if decision is None:
            return f"D1 gate '{label}' is not decided yet"
        answer = ChangeService.GATE_DECISION_LABELS.get(decision, decision)
        return f"D1 gate '{label}' is not answered Yes (it is {answer})"

    @staticmethod
    async def unmapped_check_categories(
        session: AsyncSession, change: ChangeRequest,
    ) -> list[str]:
        """Item categories among the impacted parts with no check-workflow
        template — kickoff would have nothing to spawn for them."""
        from app.models.workflow import CheckWorkflowStandard
        part_ids = [i.part_id for i in change.impacted_items]
        if not part_ids:
            return []
        cats = {c for (c,) in await session.execute(
            select(Part.item_category).where(Part.id.in_(part_ids)))}
        mapped = {c for (c,) in await session.execute(
            select(CheckWorkflowStandard.item_category).where(
                CheckWorkflowStandard.item_category.in_(cats)))}
        return sorted(cats - mapped)

    @staticmethod
    def next_step_target(change: ChangeRequest) -> Optional[str]:
        """The onward status the cockpit is working towards, if any. Where a
        stage forks, the main road: a customer change goes to its quote, an
        internal one straight to approval. An engineering review has no next
        stage to work towards: its review answers release it; a mother-plant
        change goes from scoping straight to approved."""
        from app.services import mother_plants as mp
        from app.services.engineering_review_service import is_review
        if is_review(change):
            return None
        if change.status == "scoping" and mp.is_mother_plant(change):
            return "approved"
        if change.status == "costing":
            return "quoting" if change.customer_relevant else "approved"
        if change.status == "rejected":
            return "closed" if (change.customer_relevant
                                and change.rejection_sent_at is None) else None
        return {
            "captured": "scoping", "scoping": "in_assessment",
            "in_assessment": "costing", "quoting": "quoted", "quoted": "approved",
            "approved": "in_implementation", "in_implementation": "in_validation",
            "in_validation": "released", "released": "closed",
        }.get(change.status)

    @staticmethod
    async def next_step_missing(
        session: AsyncSession, change: ChangeRequest,
    ) -> Optional[dict]:
        """What still stands between the change and its next stage, as the
        cockpit's "why blocked" checklist (spec §0: rule, owner, due, allowed
        exits; impossible buttons hidden).

        Each item is {"key", "kind", "n"?, "detail"?, "rule"?, "who"?,
        "exits"?, "override"?}. `kind` says what the item costs to skip:
        "hard" cannot be bypassed, "soft" is a _guard rule an approved
        override bound to `rule` lifts, "todo" is the stage's own work that no
        guard enforces but somebody still owes. `who` names the owner (and
        due) in words; `exits` lists a hard rule's only ways out
        (concession, absorb, customer_accepts, sign); `override` is the
        rule's override when one is asked or approved ({id, status}). The
        keys are stable codes — the UI owns the wording in both languages.
        Mirrors _guard_reasons and the hard checks in transition(); when
        those change, this has to follow, or the checklist lies about what
        blocks.
        """
        from app.services import cm_switches
        to = ChangeService.next_step_target(change)
        if to is None:
            return None
        items: list[dict] = []
        overrides: dict = {}

        from app.services.cm_rules import DECIDE_ONLY_RULES as _DECIDE

        def add(key: str, kind: str, **extra) -> None:
            rule = extra.get("rule")
            if kind == "soft" and rule in _DECIDE:
                # A6-07: decided on its own card, never overridden (the
                # stage-state's 'decide'); the UI reads the kind
                kind = "decide"
            if rule is not None and kind == "soft":
                if not overrides:  # read only when a soft rule is listed
                    overrides.update({(d.to_status, d.guard_key): d
                                      for d in change.transition_deviations
                                      if d.status in ("pending", "approved")})
                    overrides.setdefault(None, None)
                d = overrides.get((to, rule))
                if d is not None:
                    extra["override"] = {"id": d.id, "status": d.status}
            items.append({"key": key, "kind": kind,
                          **{k: v for k, v in extra.items() if v is not None}})

        if to == "scoping":
            for m in await ChangeService.kickoff_missing(session, change):
                add({"description": "description",
                     "at least one attachment": "attachment",
                     "quote deadline": "quote_deadline",
                     "change lead": "lead",
                     # §2 (SCOPING_V2)
                     "customer file": "customer_file",
                     "what is wrong today": "problem",
                     "target": "target",
                     "need-by date": "need_by",
                     "urgent reason": "urgent_reason"}.get(m, m),
                    "soft", rule="capture_incomplete")
        elif to == "approved" and change.status == "scoping":
            # Mother plant: MotherPlantService.approval_blocker, all hard.
            from app.services.mother_plant_service import MotherPlantService
            from app.services.cm_switches import impact_confirm_step
            if not change.impacted_items:
                add("impacted_items", "hard")
            elif change.impact_confirmed_at is None and impact_confirm_step(change):
                add("impact_confirmed", "hard")
            if not await MotherPlantService.receipts(session, change):
                add("team_informed", "hard")
            if change.mother_plant_sop is None:
                add("mother_plant_sop", "hard")
        elif to == "in_assessment":
            from app.services.meeting_service import MeetingService
            latest = change.meetings[-1] if change.meetings else None
            if latest is None or latest.decision is not None:
                add("follow_up_meeting" if latest is not None
                    and latest.decision == "needs_info" else "meeting", "hard")
            from app.services.cm_switches import impact_confirm_step
            if not change.impacted_items:
                add("impacted_items", "hard")
            elif change.impact_confirmed_at is None and impact_confirm_step(change):
                # Switch off: the set locks itself at the 'proceed' decision.
                add("impact_confirmed", "hard")
            elif (change.impact_confirmed_at is None and latest is not None
                    and latest.decision is None):
                # A6-07 (R5): the set locks only when the meeting decides
                # 'proceed' (confirm step off); with the meeting open that
                # decision is the next action, owned by the lead / PM
                add("meeting_decision", "hard", exits=["decide_proceed"],
                    who=(f"Lead: {change.lead_name}" if change.lead_name
                         else "Project Management"))
            if change.lead_id is None:
                add("lead", "soft", rule="no_lead")
            if (change.customer_relevant and change.required_by_date is None
                    and change.flip_answer != "notification"):
                add("quote_deadline", "soft", rule="no_quote_deadline")
            # HARD #7 (SCOPING_V2): Quality's PPAP decision; the flip's Sales
            # answer; each with its owner and due (proceed_holds)
            from app.models.change import ChangeChangelog
            entered = (await session.execute(
                select(func.max(ChangeChangelog.performed_at)).where(
                    ChangeChangelog.change_id == change.id,
                    ChangeChangelog.field_name == "status"))).scalar()
            holds = {h["key"]: h for h in await MeetingService.proceed_holds(
                session, change, entered=entered or change.created_at)}
            for key in ("ppap_decision", "customer_flip", "scope_definition"):
                if key in holds:
                    add(key, "hard", who=holds[key]["owner"])
            # §3 "Not routed" (SOFT, A2-03): check items whose owner the
            # meeting skips; proceed routes that department as C, the lead
            # may pick R or reassign first (no override: nothing is refused)
            unrouted = MeetingService.unrouted_check_owners(change)
            if unrouted:
                add("unrouted_checks", "todo", n=len(unrouted),
                    who=change.lead_name or "Project Management")
            # HARD #2: questions and cancel votes; C33 check items go along
            concerns = MeetingService.open_blocking(change)
            if concerns:
                add("open_concerns", "hard", n=len(concerns))
        if to in ("costing", "quoting") and change.status in (
                "in_assessment", "costing"):
            from app.services.change_routing_service import ChangeRoutingService
            blocking = await ChangeRoutingService.blocking_rows(session, change)
            open_rows = [a for a in blocking
                         if a.effective_status not in ("submitted", "waived")]
            # A3-02: open check items of a department that owes no submit
            # (consulted) go on the same line; in costing the C5 line names them
            from app.services.meeting_service import MeetingService
            checks = (await MeetingService.open_check_text(
                session, change, frozenset(a.department_id for a in open_rows))
                if to == "costing" and change.status == "in_assessment" else None)
            if not blocking or open_rows or checks:
                names = await ChangeRoutingService._department_names(
                    session, [a.department_id for a in open_rows])
                # A3-08: the override approved for costing carries to quoting
                # (the same waiting list the transition reads)
                carried = (ChangeService.carried_assessments_override(
                    change, to, await ChangeRoutingService.blocking_waiting(session, change))
                    if to == "quoting" and change.status == "costing" else None)
                add("assessments", "soft", n=len(open_rows), rule="assessments_open",
                    who=" · ".join(x for x in (", ".join(names), checks) if x) or None,
                    **({"override": {"id": carried.id, "status": "approved"}}
                       if carried is not None else {}))
            if any(a.verdict == "not_feasible" for a in change.assessments):
                add("not_feasible", "soft", rule="not_feasible")
            if (change.routing is not None
                    and change.routing.deviation_status == "pending_approval"):
                add("routing_deviation", "soft", rule="routing_deviation_pending")
        if change.status == "costing":
            pending = await ChangeService.costing_pending_department_ids(session, change)
            if cm_switches.on("ASSESSMENT_V2"):
                # C5: closing costing waits for every finalized costing (and
                # §1: open rechecks, the lead's new-index question)
                text = await ChangeService.costing_not_finalized_text(session, change)
                if text:
                    add("costing_input", "soft", n=len(pending) or 1,
                        rule="costing_not_finalized",
                        who=text.removeprefix("Costing not finalized: ") or None)
            elif pending:
                add("costing_input", "todo", n=len(pending))
            if to == "approved" and (
                    change.internal_approved_at is None
                    or await ChangeService.internal_approval_outgrown(session, change)):
                add("internal_approval", "hard",
                    who=await ChangeService.internal_approver_text(session, change))
        if to == "quoted" and change.quoted_price is None:
            add("quoted_price", "soft", rule="no_quoted_price")
        if to == "approved" and change.status == "quoted":
            if change.customer_response != "accepted":
                owner = None
                if change.sales_owner_id is not None:
                    from app.services.change_plan_service import ChangePlanService
                    owner = (await ChangePlanService._user_names(
                        session, [change.sales_owner_id])).get(change.sales_owner_id)
                add("customer_accepted", "hard", who=owner, exits=["record_answer"])
            if cm_switches.on("COMMERCIAL_V2"):
                sides, latest = await ChangeService.signoff_sides_missing(session, change)
            else:
                sides, latest = [s for s, by in (("pm", change.pm_signed_by),
                                                 ("quality", change.quality_signed_by))
                                 if by is None and s in cm_switches.signoff_sides()], None
            for side in sides:
                add(f"{side}_signoff", "hard", exits=["sign"], sides=[side],
                    detail=f"v{latest.version}" if latest is not None else None)
        if (change.status in ("approved", "in_implementation") and change.customer_relevant
                and cm_switches.on("COMMERCIAL_V2") and cm_switches.on("RELEASE_V2")
                and getattr(change, "origin", None) not in ("mother_plant", "engineering_review")
                and (change.pm_signed_by is not None or change.quality_signed_by is not None
                     or change.start_at_risk_approved_at is not None)):
            # C14: a re-sign owed after approval (an accepted supplement, a
            # start at risk) is a sign button now; HARD only at release (#9)
            sides, latest = await ChangeService.signoff_sides_missing(session, change)
            for side in ChangeService.resign_sides(change, sides, latest):
                add(f"{side}_signoff", "todo", exits=["sign"], sides=[side],
                    detail=f"v{latest.version}" if latest is not None else None)
        if to in ("in_implementation", "released"):
            text = await ChangeService.index_pending_text(session, change)
            if text:
                add("index_pending", "soft", rule="index_pending",
                    detail=text.removeprefix("Newer index pending: "))
        if to == "in_implementation":
            if change.bank_build_mode is None:
                add("bank_build", "todo")
            if change.impact_confirmed_at is None:
                add("impact_confirmed", "soft", rule="impact_not_confirmed")
            missing = await ChangeService.unmapped_check_categories(session, change)
            if missing:
                add("check_mapping", "soft", detail=", ".join(missing),
                    rule="check_mapping_missing")
            if change.timing_validated_at is None and change.status == "approved":
                add("timing_validated", "soft", rule="timing_not_validated")
        if to == "in_validation":
            n = sum(1 for i in change.impacted_items if i.resulting_revision_id is None)
            if n:
                add("resulting_revisions", "soft", n=n,
                    rule="resulting_revisions_missing")
            # C21: the Tool Engineer's tool change is done for every tool
            open_tools = await ChangeService.open_tool_changes(session, change)
            if open_tools:
                add("tool_change", "soft", n=len(open_tools), rule="tool_change_open",
                    who="Tool Engineer: " + ", ".join(open_tools))
        if to == "released":
            from app.services.validation_service import ValidationService
            checks = await ValidationService.list_checks(session, change)
            if cm_switches.on("RELEASE_V2"):
                # C7 / HARD #3: a failed check holds until a retest passes or
                # a concession covers it; checks not answered yet stay soft.
                failed, _ = await ValidationService.release_parts(session, change)
                if failed:
                    names = failed.removeprefix("Validation failed: ").split(". ")[0]
                    add("validation_failed", "hard", exits=["concession"],
                        who=names, n=len(names.split(", ")))
                outstanding = sum(1 for r in checks if r.status not in ("passed", "failed"))
                if outstanding:
                    add("validation_open", "soft", n=outstanding, rule="validation_open")
            else:
                failed = sum(1 for r in checks if r.status == "failed")
                if failed:
                    add("validation_failed", "soft", n=failed, rule="validation_failed")
                elif any(r.status != "passed" for r in checks):
                    add("validation_open", "soft",
                        n=sum(1 for r in checks if r.status != "passed"),
                        rule="validation_open")
            progress = await ChangeService.implementation_progress(session, change)
            if not progress["ready_to_go"]:
                add("check_workflows", "soft",
                    n=sum(1 for e in progress["items"] if not e["ready"]),
                    rule="check_workflows_open")
            from app.services.validation_issue_service import ValidationIssueService
            from app.services.release_service import ReleaseService
            n = await ValidationIssueService.open_count(session, change)
            if n:
                if cm_switches.on("RELEASE_V2"):
                    # T12: issues whose check passed and only waits on
                    # APQP's limits confirm are APQP's, not Quality's
                    waits = await ValidationIssueService.open_limits_waits(
                        session, change)
                    add("validation_issues", "hard", n=n, exits=["concession"],
                        who=("; ".join(waits) if waits and len(waits) == n
                             else None))
                else:
                    add("validation_issues", "soft", n=n, rule="validation_issues_open")
            n = await ReleaseService.open_count(session, change)
            if n:
                add("release_checklist", "soft", n=n, rule="release_checklist_open")
            if change.lessons_done_at is None:
                add("lessons", "soft", rule="lessons_missing")
            n = await ReleaseService.open_deviation_count(session, change)
            if n:
                add("plan_deviations", "soft", n=n, rule="plan_deviations_open")
            # P2-6 (Christoph 2026-11-02): an Assumed customer answer not
            # confirmed yet (HARD; our team's / a supplier's only warn)
            if cm_switches.ASSUMED_CUSTOMER_BLOCKS_RELEASE:
                lines = (await ChangeService.open_assumptions(session, change))["customer"]
                if lines:
                    add("customer_assumptions", "hard", exits=["confirm_assumption"],
                        n=len(lines), detail="; ".join(lines))
            if (cm_switches.on("RELEASE_V2")
                    and await ChangeService.signoff_offer_refusal(session, change)):
                # the same rule as the HARD refusal (one truth, R37)
                sides, latest = await ChangeService.signoff_sides_missing(session, change)
                if sides:
                    # the way out is a button: sign again for the latest offer
                    add("release_signoffs", "hard", exits=["sign"], sides=sides,
                        detail=f"v{latest.version}" if latest is not None else None,
                        who=" and ".join({"pm": "Project Management",
                                          "quality": "Quality"}[s] for s in sides))
        if to == "closed" and ChangeService.achieved_owed(change):
            # §11: the achieved value beside the target, a field on the
            # Release tab (SOFT, run team)
            add("achieved", "soft", rule="achieved_missing",
                detail=ChangeService.achieved_missing_text(change))
        if to == "closed" and change.price_open and cm_switches.on("COMMERCIAL_V2"):
            # HARD #9: exits are the customer's acceptance or an Absorb
            # internal: no customer to accept, the approver's Absorb is the exit
            add("price_open", "hard",
                exits=(["customer_accepts", "absorb"] if change.customer_relevant
                       else ["absorb_internal"]),
                override=next(({"id": d.id, "status": d.status}
                               for d in change.transition_deviations
                               if d.guard_key == "price_open" and d.status == "pending"),
                              None))
        if to in ("approved", "in_implementation", "released") and cm_switches.on("COMMERCIAL_V2"):
            # §6 [R3]: an open scope change card (SOFT, PM / Management OK)
            from app.services import scope_change_service as scs
            text = await scs.guard_text(session, change, to)
            if text:
                add("scope_change", "soft", rule="scope_change_uncovered",
                    detail=text.removeprefix("Scope change not covered by an offer: "))
            if to == "approved" and change.status == "quoted":
                # §7 [R4]: a lower accepted total waits for its OK
                drop = await ChangeService.price_drop_state(session, change)
                if drop is not None:
                    add("price_drop", "soft", rule="price_drop",
                        detail=f"v{drop['version']} below v{drop['prev_version']}",
                        who="Project Management or Management")
        if change.status == "rejected":
            if not await ChangeService.has_rejection_letter(session, change):
                add("rejection_letter", "hard")
            add("rejection_sent", "hard")
        for gate in change.gates:
            if GATE_TARGET_STATUS.get(gate.gate_key) == to and gate.decision != "yes":
                add("gate", "soft", detail=gate.gate_key, rule=f"gate:{gate.gate_key}")
        if any("who" not in i for i in items):
            await ChangeService._default_owners(session, change, items)
        ChangeService._item_dues(change, items)
        return {"to": to, "items": items}

    @staticmethod
    def _item_dues(change: ChangeRequest, items: list[dict]) -> None:
        """A6-07 (spec §0 Why blocked: rule, owner, due): every row gets a
        `due` (ISO) when one is known: the open assessments' earliest due
        for the assessment row, else the change's deadline (the quote
        deadline or need-by, due_rules.deadline_of)."""
        from app.services import due_rules
        deadline, _kind = due_rules.deadline_of(change)
        open_dues = [a.due_date for a in change.assessments
                     if a.status == "active" and a.due_date is not None]
        for i in items:
            if i.get("due"):
                continue
            due = (min(open_dues) if i["key"] == "assessments" and open_dues
                   else deadline)
            if due is not None:
                i["due"] = due.isoformat()

    #: Whose a why-blocked row is when the rule names nobody itself (R5): a
    #: department in words, "sales" = the Sales contact, "capture" = the
    #: capture's owner: the lead (Project Management captures and leads,
    #: migration 152), else the raiser; everything else falls to the lead.
    _ROW_OWNER = {
        "description": "capture", "attachment": "capture", "quote_deadline": "sales",
        "quoted_price": "sales", "customer_accepted": "sales",
        "lead": "Project Management", "routing_deviation": "Project Management",
        "pm_signoff": "Project Management", "quality_signoff": "Quality",
        "validation_issues": "Quality", "validation_open": "Quality",
        "validation_failed": "Quality",
        "ppap_decision": "Quality", "customer_flip": "sales",
        "scope_change": "Project Management",
        # A6-07: the bank build is Logistics' (was Scheduling, esc P2-2)
        "bank_build": "Logistics",
        # T6: the rejection letter and its sending are the Sales contact's
        # on a customer change (only Sales may confirm it)
        "rejection_letter": "sales_customer", "rejection_sent": "sales_customer",
    }

    @staticmethod
    async def _default_owners(session: AsyncSession, change: ChangeRequest,
                              items: list[dict]) -> None:
        """Fill `who` on every row that names no owner (R5: no row without
        an owner): the row's default owner, else the lead, else Project
        Management. Names only, no prices (R23)."""
        from app.services.change_plan_service import ChangePlanService
        names = await ChangePlanService._user_names(
            session, [i for i in (change.lead_id, change.sales_owner_id,
                                  change.raised_by) if i is not None])
        # R5: a role with the name, so a viewer knows whom to ask
        lead = (f"Lead: {names[change.lead_id]}" if names.get(change.lead_id)
                else "Project Management")
        sales = (f"Sales: {names[change.sales_owner_id]}"
                 if names.get(change.sales_owner_id) else "Sales")
        capture = (lead if names.get(change.lead_id)
                   else f"Raiser: {names[change.raised_by]}" if names.get(change.raised_by)
                   else lead)
        for i in items:
            if "who" in i:
                continue
            owner = ChangeService._ROW_OWNER.get(i["key"])
            i["who"] = {"sales": sales, "capture": capture, None: lead,
                        "sales_customer": sales if change.customer_relevant else lead,
                        }.get(owner, owner)

    @staticmethod
    async def _guard(session: AsyncSession, change: ChangeRequest, to_status: str):
        """Return None if soft-OK, else the first soft refusal (a str that
        carries its rule key as `.key`, cm_rules.GuardReason)."""
        reasons = await ChangeService._guard_reasons(session, change, to_status)
        return reasons[0] if reasons else None

    @staticmethod
    async def _guard_reasons(session: AsyncSession, change: ChangeRequest,
                             to_status: str) -> list:
        """Every soft rule that holds this hop, in the order the refusal names
        them, each a cm_rules.GuardReason (text + rule key). An override is
        bound to one rule (C6): a hop held by two rules needs two overrides."""
        from app.services.cm_rules import GuardReason as R
        from app.services import cm_switches
        out: list = []
        # Capture is Project Management's job (migration 152), scoping is the
        # project team's: kickoff means
        # handing over a request someone can actually work on. That needs the
        # what (description), the evidence (at least one attachment) and — for
        # customer-relevant changes — the quote deadline. Impact is NOT required
        # here anymore: it is defined during scoping and hard-locked before
        # assessment. Deliberately soft, so an urgent request can proceed on an
        # approved deviation with the override on the record.
        if to_status == "scoping":
            missing = await ChangeService.kickoff_missing(session, change)
            if missing:
                out.append(R("capture_incomplete",
                             "Incomplete capture: missing " + ", ".join(missing)
                             + " before scoping"))
        if to_status == "in_assessment":
            if len(change.impacted_items) == 0:
                out.append(R("no_impacted_items", "No impacted items added yet"))
            if change.lead_id is None:
                out.append(R("no_lead", "No lead (project manager) assigned"))
            # Internal changes have no quote deadline; only customer-relevant
            # changes must set the required-by date before assessment. A
            # flipped change whose Sales contact answered "notification only"
            # owes no quote.
            if (change.customer_relevant and change.required_by_date is None
                    and change.flip_answer != "notification"):
                out.append(R("no_quote_deadline",
                             "No quote deadline set: define it in scoping"))
            # A change that already has routing has fanned out once — the proceed
            # meeting was consumed then. Resuming from on_hold back into
            # in_assessment must not re-demand a fresh meeting (build_routing is
            # idempotent and won't re-scope). Only require the meeting on the
            # first entry, when no routing exists yet.
            from app.models.change import ChangeRouting
            existing_routing = (await session.execute(
                select(ChangeRouting.id).where(
                    ChangeRouting.change_id == change.id).limit(1)
            )).scalar_one_or_none()
            if existing_routing is None:
                proceed = (await session.execute(
                    select(ChangeMeeting.id).where(
                        ChangeMeeting.change_id == change.id,
                        ChangeMeeting.decision == "proceed").limit(1)
                )).scalar_one_or_none()
                if proceed is None:
                    out.append(R("no_proceed_meeting",
                                 "No scoping meeting with decision 'proceed' recorded"))
        # The costing-side guards hold for BOTH costing hops: entering costing,
        # and leaving it to write the offer. A quote built while an assessment
        # is still open or a routing deviation is unapproved is a quote for
        # work nobody has agreed to do.
        if to_status in ("costing", "quoting"):
            from app.services.change_routing_service import ChangeRoutingService
            waiting = await ChangeRoutingService.blocking_waiting(session, change)
            # A3-02: a consulted department's open check items hold the move
            # to costing on the same rule (in costing the C5 line names them)
            checks = None
            if to_status == "costing" and change.status == "in_assessment":
                from app.services.meeting_service import MeetingService
                open_ids = frozenset(
                    a.department_id
                    for a in await ChangeRoutingService.blocking_rows(session, change)
                    if a.effective_status not in ("submitted", "waived"))
                checks = await MeetingService.open_check_text(session, change, open_ids)
            if waiting is None:
                out.append(R("assessments_open",
                             "Not all responsible/accountable assessments are submitted"
                             + (f" · {checks}" if checks else "")))
            elif waiting:
                out.append(R("assessments_open",
                             "Not all responsible/accountable assessments are "
                             f"submitted: waiting on {', '.join(waiting)}"
                             + (f" · {checks}" if checks else "")))
            elif checks:
                out.append(R("assessments_open", checks))
            submitted = [a for a in change.assessments if a.verdict != "pending"]
            if any(a.verdict == "not_feasible" for a in submitted):
                out.append(R("not_feasible",
                             "An assessment is 'not feasible': reject, go back to "
                             "scoping, or ask for an override"))
            routing = change.routing
            if routing is not None and routing.deviation_status == "pending_approval":
                out.append(R("routing_deviation_pending",
                             "Routing change waits for its decision (decide "
                             "the added department)"))
        # C5 (spec §5): closing costing - into the quote, or an internal
        # change straight to approval - waits for every department's
        # finalized costing. SOFT: the lead may override it (urgent quote).
        if (change.status == "costing" and to_status in ("quoting", "approved")
                and cm_switches.on("ASSESSMENT_V2")):
            text = await ChangeService.costing_not_finalized_text(session, change)
            if text:
                out.append(R("costing_not_finalized", text))
        # §7 [R4] price diff (COMMERCIAL_V2): an accepted total below the
        # last version sent before it waits for a PM / Management OK.
        if (to_status == "approved" and change.status == "quoted"
                and cm_switches.on("COMMERCIAL_V2")):
            drop = await ChangeService.price_drop_state(session, change)
            if drop is not None:
                # no amounts (R23): every viewer reads why-blocked
                out.append(R("price_drop",
                             f"Accepted v{drop['version']} is below "
                             f"v{drop['prev_version']}: a Project Management or "
                             "Management member gives the OK"))
        # §6 [R3] SOFT scope_change_uncovered: an open scope change card
        if to_status in ("approved", "in_implementation", "released"):
            from app.services import scope_change_service
            text = await scope_change_service.guard_text(session, change, to_status)
            if text:
                out.append(R("scope_change_uncovered", text))
        # §8-9 (RELEASE_V2) SOFT index_pending: a newer customer index the
        # change has not settled (an open recheck, the lead's question, an
        # index of an impacted part waiting for triage)
        if to_status in ("in_implementation", "released"):
            text = await ChangeService.index_pending_text(session, change)
            if text:
                out.append(R("index_pending", text))
        # 'quoted' means the offer is out with the customer, so by then there
        # is a price. Writing it is the whole content of the 'quoting' stage.
        if to_status == "quoted":
            if change.quoted_price is None:
                out.append(R("no_quoted_price", "No quoted price recorded"))
        if to_status == "in_validation":
            missing = [i for i in change.impacted_items if i.resulting_revision_id is None]
            if missing:
                out.append(R("resulting_revisions_missing",
                             "Some impacted items have no resulting revision"))
            open_tools = await ChangeService.open_tool_changes(session, change)
            if open_tools:
                out.append(R("tool_change_open",
                             "Tool change not done (Tool Engineer): "
                             + ", ".join(open_tools)))
        if to_status == "in_implementation":
            if change.impact_confirmed_at is None:
                out.append(R("impact_not_confirmed", "impact_not_confirmed"))
            missing = await ChangeService.unmapped_check_categories(session, change)
            if missing:
                out.append(R("check_mapping_missing",
                             "no check-workflow template mapped for item "
                             f"category: {', '.join(missing)}"))
            # The detailed plan is what the customer is told and what every
            # team works to. Implementation starting on a plan nobody
            # confirmed is how "we never agreed to that date" happens. Guarded
            # on the FIRST start of implementation: out of 'approved', or out
            # of 'on_hold' when the hold was taken before implementation ever
            # began (otherwise approved -> on_hold -> in_implementation would
            # walk around the guard). Resuming a hold taken during
            # implementation, and looping back from validation, re-enter a
            # plan that was already live and stay exempt.
            if change.timing_validated_at is None and (
                    change.status == "approved"
                    or (change.status == "on_hold"
                        and await ChangeService._approved_not_yet_implemented(
                            session, change))):
                out.append(R("timing_not_validated",
                             "Timing not validated - every responsible team must "
                             "confirm the detailed plan"))
        if to_status == "released":
            # Stage 9 first: "the Tool Engineer's weight check failed" is a
            # more useful refusal than "2 of 5 revisions have not completed
            # their check workflow", and it is the one somebody can act on
            # today. Silent for changes with no validation rows at all — see
            # ValidationService.release_blocker. C7 (RELEASE_V2): a failed
            # check and an open issue are HARD (transition), not here; the
            # checks still open stay soft.
            from app.services.validation_service import ValidationService
            from app.services.validation_issue_service import ValidationIssueService
            if cm_switches.on("RELEASE_V2"):
                failed, outstanding = await ValidationService.release_parts(
                    session, change)
                if outstanding:
                    out.append(R("validation_open", outstanding))
            else:
                blocker = await ValidationService.release_blocker(session, change)
                if blocker is not None:
                    out.append(R("validation_failed" if blocker.startswith(
                        "Validation failed") else "validation_open", blocker))
                # Validation issues (spec §12): open ones hold the release; a
                # transferred issue does not (the follow-up change carries it).
                blocker = await ValidationIssueService.release_blocker(session, change)
                if blocker is not None:
                    out.append(R("validation_issues_open", blocker))
            from app.services.release_service import ReleaseService
            not_ready = ReleaseService.not_ready_message(
                await ChangeService.implementation_progress(session, change))
            if not_ready:
                out.append(R("check_workflows_open", not_ready))
            # Stage 10: the paperwork around the part (release checklist),
            # the lessons-learned step and the open plan deviations. After
            # the validation blocker, so the more concrete refusal wins while
            # validation is still open.
            out.extend(await ReleaseService.guard_reasons(session, change))
        if to_status == "closed" and ChangeService.achieved_owed(change):
            # §11 (RELEASE_V2): an internal change closes with what it
            # achieved beside the target (SOFT: the run team may override)
            out.append(R("achieved_missing", ChangeService.achieved_missing_text(change)))
        # Gate wiring (additive): a gate constrains its target transition only when a
        # row exists. Changes with no gate rows behave exactly as before.
        # Every rule is collected now (C6), so the gates are read on hops an
        # earlier rule used to cut short: load them if a caller has not.
        from sqlalchemy import inspect as _inspect
        if "gates" in _inspect(change).unloaded:
            await session.refresh(change, ["gates"])
        for gate in change.gates:
            if GATE_TARGET_STATUS.get(gate.gate_key) == to_status and gate.decision != "yes":
                out.append(R(f"gate:{gate.gate_key}",
                             ChangeService.gate_message(gate.gate_key, gate.decision)))
        return out

    @staticmethod
    async def index_pending_text(session: AsyncSession,
                                 change: ChangeRequest) -> Optional[str]:
        """§8-9 'newer index pending' (RELEASE_V2): the open rechecks and the
        lead's new-index question (SCOPING_V2), and a newer index of an
        impacted part still waiting for its triage."""
        if not cm_switches.on("RELEASE_V2"):
            return None
        from app.services.index_followup_service import IndexFollowupService
        lines = list(await IndexFollowupService.open_lines(session, change))
        part_ids = [i.part_id for i in change.impacted_items if i.part_id]
        if part_ids:
            from app.models.part import Part, PartRevision
            from app.models.revision_intake import RevisionIntake
            rows = (await session.execute(
                select(Part.part_number, PartRevision.revision_name)
                .select_from(RevisionIntake)
                .join(Part, Part.id == RevisionIntake.part_id)
                .join(PartRevision, PartRevision.id == RevisionIntake.revision_id)
                .where(RevisionIntake.part_id.in_(part_ids),
                       RevisionIntake.status == "pending"))).all()
            lines += [f"Index {rev} of {pn} waits for triage (Development)"
                      for pn, rev in rows]
        return ("Newer index pending: " + "; ".join(lines)) if lines else None

    @staticmethod
    async def costing_not_finalized_text(session: AsyncSession,
                                         change: ChangeRequest) -> Optional[str]:
        """C5: 'Not finalized: Process (Nathan, due Thu 22 Oct), Toolshop'.
        One entry per department that owes its costing and has not
        finalized it; the assessment's owner and due date when known."""
        pending = await ChangeService.costing_pending_department_ids(session, change)
        # §1: open rechecks and the lead's new-index question hold it too
        from app.services.index_followup_service import IndexFollowupService
        index_lines = await IndexFollowupService.open_lines(session, change)
        # spec §5: a supplier wait names itself; the lead picks "Wait for
        # <vendor>" or "Price on estimate"
        wait_lines = []
        if cm_switches.on("ASSESSMENT_V2") and pending:
            from app.services import supplier_wait_service as waits
            wnames = dict((await session.execute(
                select(Department.id, Department.name).where(
                    Department.id.in_(pending)))).all())
            wait_lines = [waits.line(w, wnames.get(w.department_id))
                          for w in await waits.open_waits(session, [change.id], "costing")
                          if w.department_id in pending]
        index_lines = wait_lines + index_lines
        # A2-08: a flip still unanswered (customer index in assessment or
        # costing) would reach quoting with no Sales answer and no quote
        # deadline: the Sales contact (else Sales) answers it first
        from app.services.ppap_decision_service import flip_open
        if flip_open(change):
            index_lines.append("Customer notification or offer? "
                               f"({change.sales_owner_name or 'Sales'})")
        # A3-02 (spec §5 "check items"): a check item still open after the
        # assessment, its owning department closes it in its bucket
        if change.status == "costing":
            from app.services.meeting_service import MeetingService
            checks = await MeetingService.open_check_text(session, change)
            if checks:
                index_lines.append(checks)
        if not pending:
            return " · ".join(index_lines) if index_lines else None
        from app.services.change_plan_service import ChangePlanService
        by_dept = {a.department_id: a for a in change.assessments}
        names = dict((await session.execute(
            select(Department.id, Department.name).where(
                Department.id.in_(pending)))).all())
        owners = await ChangePlanService._user_names(
            session, [getattr(by_dept.get(d), "owner_id", None)
                      or getattr(by_dept.get(d), "responsible_id", None)
                      for d in pending])
        parts = []
        for d in pending:
            a = by_dept.get(d)
            who = owners.get((a.owner_id or a.responsible_id) if a else None)
            due = a.due_date.strftime("due %a %d %b") if a and a.due_date else None
            extra = ", ".join(x for x in (who, due) if x)
            parts.append(f"{names.get(d, f'dept {d}')}" + (f" ({extra})" if extra else ""))
        return " · ".join(["Costing not finalized: " + ", ".join(parts)] + index_lines)

    #: A new review date says why in a few words (Christoph 2026-11-02).
    HOLD_MOVE_REASON_MIN = 5

    @staticmethod
    async def move_hold_review(session: AsyncSession, change: ChangeRequest,
                               user, review_date: date, reason: Optional[str]) -> None:
        """Set a new review date on a change on hold (Christoph 2026-11-02):
        the lead, a Project Management member or an admin, with a short
        reason; the date and the reason go on the changelog. The reminder
        and the escalation start over from the new date (their notices are
        keyed by the date). Raises PermissionError / ChangeError."""
        from app.services import hold_review
        from app.services.change_people import holds_lead
        from app.services.meeting_service import MeetingService
        if not (user.effective_role == "admin" or holds_lead(change, user)
                or await MeetingService.user_is_pm_member(session, user)):
            raise PermissionError(
                "Only the change lead, Project Management or an admin may set "
                "a new review date for the hold")
        if change.status != "on_hold":
            raise ChangeError("Only a change on hold has a review date")
        why = (reason or "").strip()
        if len(why) < ChangeService.HOLD_MOVE_REASON_MIN:
            raise ChangeError("Say in a few words why the hold is checked again "
                              "later (the reason is on the history)")
        refusal = hold_review.date_refusal(review_date)
        if refusal:
            raise ChangeError(refusal)
        old = change.hold_review_date
        if old == review_date:
            raise ChangeError("That is the review date already: pick another day")
        change.hold_review_date = review_date
        from app.core.display import fmt_date
        await ChangeService.append_changelog(
            session, change, "hold_review_moved",
            f"Hold review moved {fmt_date(old)} -> {fmt_date(review_date)}: {why}",
            user.id, field_name="hold_review_date",
            old_value=old.isoformat() if old else None,
            new_value=review_date.isoformat(), notes=why)
        await session.flush()

    @staticmethod
    async def _status_before_hold(session: AsyncSession,
                                  change: ChangeRequest) -> Optional[str]:
        """The status the change had before its latest hop to 'on_hold', from
        the status changelog; None when no such hop was recorded (legacy)."""
        row = (await session.execute(
            select(ChangeChangelog.old_value).where(
                ChangeChangelog.change_id == change.id,
                ChangeChangelog.field_name == "status",
                ChangeChangelog.new_value == json.dumps("on_hold"))
            .order_by(ChangeChangelog.performed_at.desc(),
                      ChangeChangelog.id.desc()).limit(1))).first()
        if row is None or row[0] is None:
            return None
        try:
            return json.loads(row[0])
        except (TypeError, ValueError):
            return row[0]

    @staticmethod
    async def _approved_not_yet_implemented(session: AsyncSession,
                                            change: ChangeRequest) -> bool:
        """The change was commercially approved (customer acceptance or the
        internal approval, or a recorded hop to 'approved') and has never
        been in implementation. Read from the status changelog."""
        statuses = {v for (v,) in (await session.execute(
            select(ChangeChangelog.new_value).where(
                ChangeChangelog.change_id == change.id,
                ChangeChangelog.field_name == "status"))).all()}
        if json.dumps("in_implementation") in statuses:
            return False
        return (json.dumps("approved") in statuses
                or change.accepted_offer_id is not None
                or change.internal_approved_at is not None
                or change.customer_response == "accepted")

    @staticmethod
    async def _cancel_engine_work(session: AsyncSession, change: ChangeRequest,
                                  user_id: int) -> None:
        """Cancel every active workflow instance this change spawned.

        Two producers: the change-scoped assessment/costing flow
        (WfInstance.change_id) and the ECN flows on part revisions the change
        originated. Each instance is canceled with its open tasks waived (see
        WorkflowService.cancel_workflow) — otherwise the tasks outlive the
        change on everyone's list, which is exactly the leak this closes."""
        from app.models.workflow import WfInstance
        from app.services.workflow_service import WorkflowService
        instances = (await session.execute(
            select(WfInstance).where(
                WfInstance.status == "active",
                (WfInstance.change_id == change.id)
                | WfInstance.part_revision_id.in_(
                    select(PartRevision.id).where(
                        PartRevision.originating_change_id == change.id)),
            ))).scalars().all()
        for inst in instances:
            await WorkflowService.cancel_workflow(
                session, inst.id, user_id,
                reason=f"Change {change.change_number} cancelled")
        if instances:
            await ChangeService.append_changelog(
                session, change, "engine_work_cancelled",
                f"{len(instances)} workflow instance(s) canceled with the "
                "change; open tasks waived", user_id,
                new_value={"instance_ids": [i.id for i in instances]})

    @staticmethod
    async def close_engine_work(session: AsyncSession, change: ChangeRequest,
                                user_id: int, *, why: str) -> list[int]:
        """After release (or close): no workflow of this change stays open.

        The revisions' check workflows are through once the change released
        them, even when a deviation let the release go ahead of them: left
        active, their tasks stayed on dashboards and My Tasks for work that
        no longer gates anything (final walk P2-4). Each still-active
        instance (the revisions' ECN flows and the change's own
        assessment/costing flow) is closed: open tasks waived with `why` as
        their note; a revision flow is canceled (its checks were not all
        done: the record says so), the change's own flow completed, unless
        the change was rejected or cancelled: then its own flow never
        finished either and is canceled too. Returns the closed instance ids."""
        from app.models.workflow import WfInstance, WfInstanceTask
        instances = (await session.execute(
            select(WfInstance).where(
                WfInstance.status == "active",
                (WfInstance.change_id == change.id)
                | WfInstance.part_revision_id.in_(
                    select(PartRevision.id).where(
                        PartRevision.originating_change_id == change.id)),
            ))).scalars().all()
        now = datetime.utcnow()
        for inst in instances:
            open_tasks = (await session.execute(
                select(WfInstanceTask).where(
                    WfInstanceTask.instance_id == inst.id,
                    WfInstanceTask.status.in_(("pending", "active", "noted"))
                ))).scalars().all()
            for t in open_tasks:
                t.status = "waived"
                t.notes = (f"{t.notes}\n{why}" if t.notes else why)
            if inst.change_id is not None and change.status not in ("rejected", "cancelled"):
                inst.status = "completed"
                inst.completed_at = now
            else:
                inst.status = "canceled"
                inst.canceled_at = now
                inst.canceled_by = user_id
                inst.cancel_reason = why
        await session.flush()
        if instances:
            await ChangeService.append_changelog(
                session, change, "engine_work_closed",
                f"{len(instances)} workflow instance(s) closed: {why}; open "
                "tasks waived", user_id,
                new_value={"instance_ids": [i.id for i in instances]})
        return [i.id for i in instances]

    @staticmethod
    def _impact_lock_refusal(change: ChangeRequest, to_status: str) -> None:
        """HARD #1: assessment never starts on an unlocked impacted set."""
        if to_status == "in_assessment" and change.impact_confirmed_at is None:
            from app.services.cm_switches import impact_confirm_step
            raise ChangeError(
                "Impacted set is not locked: confirm impacted items before "
                "starting assessment" if impact_confirm_step(change) else
                "Impacted set is not locked: it locks when the scoping "
                "meeting decides 'proceed'")

    @staticmethod
    async def transition(
        session: AsyncSession, change: ChangeRequest, to_status: str,
        user_id: int, *, cancellation_reason: Optional[str] = None,
        rejection_reason: Optional[str] = None,
        reopen_reason: Optional[str] = None,
        reason: Optional[str] = None,
        logged_rules: tuple = (),
        at_risk: bool = False,
        hold_until: Optional[date] = None,
    ) -> ChangeRequest:
        """`hold_until`: into on_hold, the review date (Christoph
        2026-11-02; default today + 2 weeks, hold_review.date_refusal).
        `logged_rules`: soft rules a system hand-over passes without an
        override, named in the changelog instead (C9: a full ECR from the
        intake goes to scoping with what its capture still misses).
        `at_risk`: only StartAtRiskService.approve's own hop (§7a); a later
        quoted -> approved (after a hold) needs HARD #4 again."""
        if to_status not in CHANGE_STATUSES:
            raise ChangeError(f"Unknown status '{to_status}'")
        # §7a: a start at risk approved by a PM member takes the change to
        # 'approved' from costing, quoting or quoted, without the customer's yes
        at_risk = (at_risk and to_status == "approved" and change.customer_relevant
                   and change.start_at_risk_approved_at is not None
                   and change.status in ("costing", "quoting", "quoted")
                   and cm_switches.on("START_AT_RISK"))
        allowed = ALLOWED_TRANSITIONS.get(change.status, set())
        if to_status not in allowed and not at_risk:
            raise ChangeError(f"Cannot move from '{change.status}' to '{to_status}'")
        if to_status == "costing":
            # Entering costing wakes the later routing stages: the engine
            # advances and the routing repair runs. Take the instance lock
            # before anything is written, the one lock order every routing
            # write path keeps.
            from app.services.change_routing_service import ChangeRoutingService
            await ChangeRoutingService.lock_instance(session, change.id)

        # Mother-plant side track (spec §14): no assessment, costing or
        # quote, ever; scoping -> approved is its own hop, hard-gated on the
        # impact lock and the team being informed (no deviation bypasses it).
        from app.services import mother_plants as mp
        mother_plant = mp.is_mother_plant(change)
        if mother_plant and to_status in mp.MOTHER_PLANT_SKIPPED:
            raise ChangeError(
                f"A change from {mp.plant_name(change)} has no assessment, "
                "costing or quote: it goes from scoping to approved")
        # Engineering review (spec §17): the review answers release it; a full
        # ECR is reached by escalating, never by a status hop.
        from app.services.engineering_review_service import review_refusal
        refusal = review_refusal(change, to_status)
        if refusal is not None:
            raise ChangeError(refusal)
        if change.status == "scoping" and to_status == "approved":
            if not mother_plant:
                raise ChangeError(
                    f"Only a change from {mp.FALLBACK_NAME} goes from scoping "
                    "straight to approved")
            from app.services.mother_plant_service import MotherPlantService
            blocker = await MotherPlantService.approval_blocker(session, change)
            if blocker is not None:
                raise ChangeError(blocker)
            # No manual confirm on this track while the switch is off: going
            # to approved locks the picked set (the mother plant's 'proceed').
            await ChangeService.auto_lock_impact(
                session, change, user_id, "the move to approved")

        # §7a: an at-risk change put on hold (after a decline) resumes to
        # 'approved', where it was: it was approved at risk, not on HARD #4
        resumed_at_risk = (change.status == "on_hold"
                           and change.start_at_risk_approved_at is not None)
        # HARD gates: the approval decision cannot be forced.
        if (to_status == "approved" and not mother_plant and not at_risk
                and not resumed_at_risk):
            if change.customer_relevant:
                if change.customer_response != "accepted":
                    raise ChangeError("Customer has not accepted the offer")
                if not cm_switches.signatures_complete(change):
                    raise ChangeError(
                        "Both PM and Quality sign-off are required"
                        if cm_switches.QUALITY_SIGNOFF_REQUIRED
                        else "The PM sign-off is required")
                if change.status == "costing":
                    raise ChangeError(
                        "Customer-relevant changes must go through the quote")
            else:
                if change.internal_approved_at is None:
                    raise ChangeError(
                        "Internal cost approval is required before approval")
                if await ChangeService.internal_approval_outgrown(session, change):
                    raise ChangeError(
                        "Costs rose after the internal approval: the approver "
                        "approves the new total first")
        if to_status in ("quoting", "quoted") and not change.customer_relevant:
            raise ChangeError(
                "Internal changes skip the quote — record internal cost approval instead")
        # HARD: a hold is resumed into the stage it was taken from.
        # Implementation starts once, out of 'approved', after the timing is
        # validated; resuming a hold taken earlier must not jump there.
        # With the pre-hold status on record, that status (or cancelled) is
        # the only way out of the hold.
        if change.status == "on_hold" and to_status != "cancelled":
            before = await ChangeService._status_before_hold(session, change)
            if before is not None and before != "on_hold" and to_status != before:
                raise ChangeError(
                    f"Resume to the stage the change was in before the hold: "
                    f"'{before}' (or cancel it)")

        # HARD precondition: recall (in_assessment -> scoping) is a correction for
        # a premature submit, not a silent undo of real work. Allowed only while no
        # assessment has been submitted or carries a non-pending verdict.
        # Spec §16: after a "not feasible" the team may take the change back
        # to scoping to reshape it. That throws submitted work away, so it
        # needs a reason, and the answers are kept on the record.
        supersede_reason = None
        if change.status == "in_assessment" and to_status == "scoping":
            started = [a for a in change.assessments
                       if a.verdict != "pending" or a.effective_status == "submitted"]
            if started:
                if not any(a.verdict == "not_feasible" for a in change.assessments):
                    raise ChangeError(
                        "Cannot recall: assessment work has already started")
                supersede_reason = (reason or "").strip()
                if not supersede_reason:
                    raise ChangeError(
                        "A reason is required to take the change back to "
                        "scoping after a 'not feasible' verdict")

        # HARD precondition: validation sending the change BACK is the stage's
        # other outcome, and it is expensive — the timeline has to be replanned
        # and the commercial terms may have to be renegotiated. A bare status
        # hop would leave nobody able to say, months later, which check failed
        # and what was agreed about it. The reason is recorded under its own
        # action ('validation_escalated') below.
        validation_escalation = (change.status == "in_validation"
                                 and to_status == "in_implementation")
        # Captured before the guard below reuses the name `reason` for its own
        # refusal string.
        escalation_note = (reason or "").strip()
        if validation_escalation and not escalation_note:
            raise ChangeError(
                "A reason is required to send a change back from "
                "validation to implementation — say what failed and what has "
                "to be replanned or renegotiated")
        # Reopening costing from quoting is the same kind of act: the numbers
        # were declared complete and now are not. Say why.
        if (change.status, to_status) == ChangeService.COSTING_REOPEN and not escalation_note:
            raise ChangeError(
                "A reason is required to reopen costing — say which numbers "
                "have to change")

        if to_status == "on_hold":
            # Christoph 2026-11-02: a hold is checked again on a date
            from app.services import hold_review
            review = hold_until or hold_review.default_date()
            why = hold_review.date_refusal(review)
            if why:
                raise ChangeError(why)
            change.hold_review_date = review
            change.hold_reason = escalation_note or None

        if to_status == "cancelled":
            if not cancellation_reason:
                raise ChangeError("Give a reason for cancelling")
            change.cancellation_reason = cancellation_reason
            change.cancelled_at = datetime.utcnow()
            # Cancelling kills the references: every active engine instance
            # this change spawned — its change-scoped assessment flow and the
            # ECN flows on its part revisions — is canceled with its open
            # tasks waived, so no task list keeps pointing at work nobody
            # will ever do.
            await ChangeService._cancel_engine_work(session, change, user_id)

        # Rejecting stops the flow dead: routing and assessments stay as they
        # are, and nothing downstream will run again unless someone reopens it.
        # That is a decision to answer for, so it carries a memo.
        reopening = change.status == "rejected" and to_status == "scoping"
        if to_status == "rejected":
            if not rejection_reason:
                raise ChangeError("rejection_reason is required to reject")
            change.rejection_reason = rejection_reason
            change.rejected_at = datetime.utcnow()
            change.rejected_by = user_id
        if reopening:
            if not reopen_reason:
                raise ChangeError("reopen_reason is required to reopen a rejected change")

        # ECR-solid HARD rules (spec §0 #3, #9): no override lifts them, so
        # they are named before any soft rule a user might ask to override.
        hard = await ChangeService.solid_hard_refusal(session, change, to_status,
                                                      at_risk=at_risk)
        if hard is not None:
            raise ChangeError(hard)

        deviation = None
        covering: list = []
        if cm_switches.on("COMMERCIAL_V2"):
            # C6: a HARD rule is named before any soft rule, so a refusal
            # never invites an override that cannot unblock the move.
            ChangeService._impact_lock_refusal(change, to_status)
            # C6: every soft rule that holds the hop needs its own approved
            # override; one bound to another rule lifts nothing here.
            covering, uncovered = await ChangeService.override_cover(
                session, change, to_status)
            logged = [r for r in uncovered if r.key in logged_rules]
            uncovered = [r for r in uncovered if r.key not in logged_rules]
            from app.services.cm_rules import DECIDE_ONLY_RULES
            overridable = [r for r in uncovered if r.key not in DECIDE_ONLY_RULES]
            if uncovered and not overridable:
                raise ChangeError(
                    f"{uncovered[0]}. {DECIDE_ONLY_RULES[uncovered[0].key]}")
            if overridable:
                reason = overridable[0]
                pending = ChangeService.pending_override(change, to_status, reason.key)
                from app.services.cm_rules import DECIDER_WORDS, decider_group, rule_label
                raise DeviationRequired(
                    f"{reason}. An approved override of '{rule_label(reason.key)}' "
                    "is required to proceed."
                    + (f" Override #{pending.id} waits for the OK of "
                       + DECIDER_WORDS[decider_group(pending.guard_key or reason.key,
                                                     to_status, change.customer_relevant)]
                       + "." if pending is not None else ""),
                    to_status=to_status, guard_reason=reason,
                    pending_deviation_id=pending.id if pending else None)
            deviation = covering[0] if covering else None
        else:
            reasons = await ChangeService._guard_reasons(session, change, to_status)
            logged = [r for r in reasons if r.key in logged_rules]
            reason = next((r for r in reasons if r.key not in logged_rules), None)
            if reason is not None:
                deviation = next(
                    (d for d in change.transition_deviations
                     if d.to_status == to_status and d.status == "approved"), None)
                if deviation is None:
                    pending = next(
                        (d for d in change.transition_deviations
                         if d.to_status == to_status and d.status == "pending"), None)
                    raise DeviationRequired(
                        f"{reason}. An approved override is required to proceed."
                        + (f" Override #{pending.id} waits for its decision."
                           if pending is not None else ""),
                        to_status=to_status, guard_reason=reason,
                        pending_deviation_id=pending.id if pending else None)
                covering = [deviation]

        # HARD gate: assessment cannot start on an unlocked impacted set. Not in
        # _guard, so no approved transition deviation can bypass it — defining and
        # locking the impacted set is always doable and cheap. Evaluated after the
        # soft guards so their more specific reasons surface first, and before the
        # deviation is consumed so a refused attempt does not burn it.
        # HARD gate: a rejected customer-relevant change is not finished until
        # the customer has been told. Not in _guard — no deviation should let a
        # customer be left waiting on an answer that was decided weeks ago.
        # Internal rejections carry no such debt and close freely.
        if (change.status == "rejected" and to_status == "closed"
                and change.customer_relevant):
            letters = (await session.execute(
                select(func.count()).select_from(ChangeAttachment).where(
                    ChangeAttachment.change_id == change.id,
                    ChangeAttachment.kind == "rejection_letter"))).scalar() or 0
            if letters == 0:
                raise ChangeError(
                    "No rejection letter on file: attach the explanation sent "
                    "to the customer before closing")
            if change.rejection_sent_at is None:
                raise ChangeError(
                    "Rejection has not been confirmed as sent: record the send "
                    "(POST /rejection-sent) before closing")

        ChangeService._impact_lock_refusal(change, to_status)

        for d in covering:
            d.status = "consumed"
        from app.services.cm_rules import ABSORB_RULE as _ABSORB, rule_label
        if cm_switches.on("COMMERCIAL_V2"):
            await ChangeService._load_deviations(session, change)
            # An approved override is an OK for the step out of THIS status:
            # one not used here lapses when the change leaves it, so it never
            # silently covers its rule again later without a new decision.
            for d in change.transition_deviations:
                if (d.status == "approved" and d not in covering
                        and d.guard_key != _ABSORB):
                    d.status = "lapsed"
                elif d.status == "pending" and d.guard_key != _ABSORB:
                    # an ask for the step out of THIS status is moot once the
                    # change left it: no dead 'Decide override' task remains
                    d.status = "withdrawn"
                    await ChangeService.append_changelog(
                        session, change, "deviation_withdrawn",
                        f"Override #{d.id} ({d.to_status}"
                        + (f", waives '{rule_label(d.guard_key)}'" if d.guard_key else "")
                        + f") withdrawn: the change moved to '{to_status}'",
                        user_id, field_name="deviation",
                        new_value={"deviation_id": d.id, "status": "withdrawn"})

        # Side effects on entry
        if to_status == "scoping" and change.status == "in_assessment":
            from app.services.change_routing_service import ChangeRoutingService
            if supersede_reason:
                from app.services.early_stage_service import EarlyStageService
                await EarlyStageService.supersede_assessments(
                    session, change, user_id, supersede_reason)
            await ChangeRoutingService.teardown_routing(session, change, user_id)
        if to_status == "in_assessment":
            await ChangeService.ensure_assessments(session, change, user_id)
            # C20: due by the assessment rule (quote deadline / need-by)
            from app.services.due_rules import apply_assessment_due
            await apply_assessment_due(session, change)
        if to_status == "in_implementation":
            await ChangeService.spawn_ecn_revisions(session, change, user_id)
        if to_status == "released":
            await ChangeService.release(session, change, user_id)
            await ChangeService.close_engine_work(
                session, change, user_id,
                why=(f"Released by {change.change_number}"
                     + (f" on override #{deviation.id}" if deviation else "")))
        if to_status == "closed":
            change.closed_at = datetime.utcnow()
            await ChangeService.close_engine_work(
                session, change, user_id,
                why=f"{change.change_number} closed")
        if to_status == "quoted" and change.quoted_at is None:
            change.quoted_at = datetime.utcnow()

        old = change.status
        change.status = to_status
        await session.flush()
        if (to_status == "quoting" and change.customer_relevant
                and cm_switches.on("ASSESSMENT_V2")):
            # spec §5 "Sales contact: ready to quote" (immediate, once)
            from app.services.notification_service import NotificationService
            title = f"Ready to quote: {change.change_number}"[:255]
            body = "Costing is closed: build and send the offer."
            link = f"/changes/{change.id}?tab=offer"
            if change.sales_owner_id and change.sales_owner_id != user_id:
                await NotificationService.notify_once(
                    session, [change.sales_owner_id], kind="task_new",
                    subject_key=f"ready_to_quote:{change.id}", title=title,
                    body=body, link=link)
            elif change.sales_owner_id is None:
                sales = (await session.execute(
                    select(Department.id).where(Department.name == "Sales"))
                ).scalar_one_or_none()
                if sales is not None:
                    await NotificationService.notify_departments_once(
                        session, [sales], change=change, kind="task_new",
                        subject_key=f"ready_to_quote:{change.id}", title=title,
                        body=body, link=link)
        if to_status == "costing":
            # Spec §16 P1-2: later routing stages wake only now (instance
            # locked at the top of this transition).
            from app.services.early_stage_service import EarlyStageService
            await EarlyStageService.wake_later_stages(session, change)
            # A6-02: every department finalized already: approval is owed now
            from app.services.decision_notices import internal_approval_owed
            await internal_approval_owed(session, change, user_id)
        if to_status in ("in_implementation", "in_validation"):
            await ChangeService.notify_stage_entered(session, change, to_status)
        # N2 / T16: the tasks these hops open are told to their owners
        from app.services import task_notices
        if to_status == "costing":
            await task_notices.on_costing(session, change, user_id)
        if to_status == "approved":
            await task_notices.on_approved(session, change, user_id)
        if to_status == "in_validation":
            await task_notices.on_validation(session, change, user_id)
        if to_status == "closed" and old == "released":
            await ChangeService.notify_closed(session, change, user_id)
        await ChangeService.notify_handover_and_end(session, change, old, to_status, user_id)
        if mother_plant and old == "scoping" and to_status == "approved":
            # After the status flips: the detailed plan is only writable in
            # approved.
            from app.services.mother_plant_service import MotherPlantService
            await MotherPlantService.on_approved(session, change, user_id)
        action = "deviated_transition" if deviation else "status_changed"
        from app.services.cm_rules import rule_label
        # C6: the trail names the rule each override waived.
        desc = f"{old} -> {to_status}" + "".join(
            f" (override #{d.id}"
            + (f" waives '{rule_label(d.guard_key)}'" if d.guard_key else "")
            + f": {d.reason})" for d in covering)
        await ChangeService.append_changelog(
            session, change, action, desc, user_id,
            field_name="status", old_value=old, new_value=to_status,
            # C1: a hold's reason rides on its status row (the run team's
            # "Resume or cancel" task reads it back)
            notes=("; ".join(d.reason for d in covering) if covering else
                   (escalation_note or None) if to_status == "on_hold" else None),
        )

        if to_status == "on_hold" and change.hold_review_date is not None:
            # every review date is on the history (Christoph 2026-11-02)
            from app.core.display import fmt_date
            await ChangeService.append_changelog(
                session, change, "hold_review_set",
                f"On hold until {fmt_date(change.hold_review_date)}", user_id,
                field_name="hold_review_date", old_value=None,
                new_value=change.hold_review_date.isoformat(),
                notes=escalation_note or None)

        if logged:
            # a system hand-over past soft rules: named, not overridden
            await ChangeService.append_changelog(
                session, change, "handover_logged",
                "Handed over with: " + "; ".join(str(r) for r in logged), user_id,
                new_value={"rules": [r.key for r in logged]})
        # Both memos get their own audit row, distinct from the status hop, so
        # the trail reads as "who rejected this and why" rather than as a bare
        # state change with a reason buried in a field.
        if to_status == "rejected":
            await ChangeService.append_changelog(
                session, change, "rejected", f"Rejected: {rejection_reason}",
                user_id, notes=rejection_reason)
        if to_status in ("rejected", "cancelled"):
            # Spec §17a: an index this change was to release waits for a new
            # triage; Development is told.
            from app.services.revision_intake_service import RevisionIntakeService
            await RevisionIntakeService.on_change_dead(session, change, user_id)
        if validation_escalation:
            await ChangeService.append_changelog(
                session, change, "validation_escalated",
                f"Validation escalated back to implementation: {escalation_note}",
                user_id, notes=escalation_note,
                old_value={"status": "in_validation"},
                new_value={"status": "in_implementation",
                           "reason": escalation_note})
        if (old, to_status) == ChangeService.COSTING_REOPEN:
            await ChangeService.append_changelog(
                session, change, "costing_reopened",
                f"Costing reopened: {escalation_note}", user_id, notes=escalation_note,
                old_value={"status": "quoting"}, new_value={"status": "costing"})
        if reopening:
            prior = change.rejection_reason
            change.rejected_at = None
            change.rejected_by = None
            change.rejection_reason = None
            await session.flush()
            await ChangeService.append_changelog(
                session, change, "reopened", f"Reopened: {reopen_reason}",
                user_id, notes=reopen_reason,
                old_value={"rejection_reason": prior}, new_value=None)
        if to_status == "scoping":
            # HARD #7: Quality's PPAP decision is needed now (told once)
            from app.services.ppap_decision_service import PpapDecisionService
            await PpapDecisionService.notify_owed(session, change, user_id)
        if to_status == "in_assessment" and old in ("captured", "scoping"):
            # §1: a new index attached before proceed: the lead's question
            # is owed from now
            from app.services.index_followup_service import IndexFollowupService
            await IndexFollowupService.notify_lead_on_assessment(session, change, user_id)
        return change

    @staticmethod
    async def spawn_ecn_revisions(session: AsyncSession, change: ChangeRequest, user_id: int):
        """One internal proposal (minor) per impacted part, under the part's
        active major — or its newest major when nothing is active yet."""
        from app.services.revision_naming import next_minor_name
        for item in change.impacted_items:
            if item.resulting_revision_id is None:
                part = await session.get(Part, item.part_id)
                parent = None
                if part is not None and part.active_revision_id:
                    parent = await session.get(PartRevision, part.active_revision_id)
                if parent is None or parent.parent_revision_id is not None:
                    # A customer major still pending triage is not the base
                    # of anything yet (spec §17a decision 4).
                    from app.models.revision_intake import waiting_revision_ids
                    parent = (await session.execute(
                        select(PartRevision)
                        .where((PartRevision.part_id == item.part_id)
                               & (PartRevision.parent_revision_id.is_(None))
                               & PartRevision.id.not_in(waiting_revision_ids()))
                        .order_by(PartRevision.created_at.desc()).limit(1))).scalar_one_or_none()
                if parent is None:
                    raise ValueError(f"Part {item.part_id} has no revision to change")
                siblings = (await session.execute(
                    select(PartRevision.revision_name)
                    .where(PartRevision.parent_revision_id == parent.id))).scalars().all()
                rev = PartRevision(
                    part_id=item.part_id,
                    revision_name=next_minor_name(parent.revision_name, list(siblings)),
                    phase=parent.phase,
                    status="draft",
                    parent_revision_id=parent.id,
                    source="internal",
                    part_phase_at_receipt=part.lifecycle_phase if part else "rfq",
                    change_reason=f"{change.change_number}: {change.title}",
                    created_by=user_id,
                    originating_change_id=change.id,
                )
                session.add(rev)
                await session.flush()
                item.resulting_revision_id = rev.id
                await ChangeService.append_changelog(
                    session, change, "revision_spawned",
                    f"Spawned ECN revision {rev.revision_name} on part {item.part_id}",
                    user_id, new_value={"revision_id": rev.id, "part_id": item.part_id},
                )
            await ChangeService._ensure_check_workflow(session, change, item, user_id)

    @staticmethod
    async def _ensure_check_workflow(session: AsyncSession, change: ChangeRequest,
                                     item: "ChangeImpactedItem", user_id: int) -> None:
        """Start the mapped check-WF instance for an impacted item's ECN
        revision. No-op if one already runs/ran, or (deviation-bypassed
        kickoff) no mapping exists — the change then stays not-ready-to-go."""
        from app.models.workflow import CheckWorkflowStandard, WfInstance
        from app.services.workflow_service import WorkflowService

        existing = (await session.execute(
            select(WfInstance).where(
                WfInstance.part_revision_id == item.resulting_revision_id,
                WfInstance.status.in_(("active", "completed")))
        )).scalars().first()
        if existing is not None:
            return
        part = await session.get(Part, item.part_id)
        standard = (await session.execute(
            select(CheckWorkflowStandard).where(
                CheckWorkflowStandard.item_category == part.item_category)
        )).scalar_one_or_none()
        if standard is None:
            return
        instance = await WorkflowService.start_workflow(
            session, item.resulting_revision_id, standard.template_id, user_id)
        await ChangeService.append_changelog(
            session, change, "check_wf_started",
            f"Check workflow started for revision {item.resulting_revision_id} "
            f"(part {item.part_id})",
            user_id, new_value={"instance_id": instance.id,
                                "revision_id": item.resulting_revision_id},
        )

    @staticmethod
    async def release(session: AsyncSession, change: ChangeRequest, user_id: int):
        # A pending customer index is released only by the change its intake
        # is linked to: one superseded, rejected or re-triaged elsewhere after
        # this change died (and was reopened) is refused, before anything moves.
        from app.services.revision_intake_service import RevisionIntakeService
        for item in change.impacted_items:
            if item.resulting_revision_id is None:
                continue
            rev = await session.get(PartRevision, item.resulting_revision_id)
            if rev is None:
                continue
            block = await RevisionIntakeService.activation_blocker(session, rev, change)
            if block:
                raise ChangeError(block)
        change.released_at = datetime.utcnow()
        change.released_by = user_id
        for item in change.impacted_items:
            if item.resulting_revision_id is None:
                continue
            rev = await session.get(PartRevision, item.resulting_revision_id)
            part = await session.get(Part, item.part_id)
            if rev is None or part is None:
                continue
            # Shared with the revision intake routes (spec §17a decision 5):
            # pointer, approved, supersedes, and a pending customer major's
            # intake side effects.
            from app.services.revision_intake_service import RevisionIntakeService
            await RevisionIntakeService.activate(
                session, rev, user_id,
                note=f"Released by {change.change_number}", change=change)
            # stamp engineering level
            item.eng_level_after = rev.revision_name
            await session.flush()
            await ChangeService.append_changelog(
                session, change, "released",
                f"Released revision {rev.revision_name} as active on part {part.id}",
                user_id, new_value={"part_id": part.id, "revision_id": rev.id},
            )
        from app.services.change_routing_service import ChangeRoutingService
        await ChangeRoutingService.promote_to_standard(session, change, user_id)

    @staticmethod
    async def get_impact_tree(session: AsyncSession, change: ChangeRequest) -> dict:
        parts = (await session.execute(
            select(Part).where(Part.project_id == change.project_id)
        )).scalars().all()
        impacted = {i.part_id: i for i in change.impacted_items}
        # The resulting revision's name, and whether it is a new customer
        # index still pending (spec §17a: "E2 · 005 pending", not "ECN #id").
        res_ids = [i.resulting_revision_id for i in change.impacted_items
                   if i.resulting_revision_id is not None]
        res_revs = {r.id: r for r in (await session.execute(
            select(PartRevision).where(PartRevision.id.in_(res_ids)))).scalars().all()} \
            if res_ids else {}
        from app.models.revision_intake import RevisionIntake, waiting_revision_ids
        res_waiting = set((await session.execute(waiting_revision_ids().where(
            RevisionIntake.revision_id.in_(res_ids)))).scalars().all()) if res_ids else set()

        def res_label(item) -> Optional[str]:
            rev = res_revs.get(item.resulting_revision_id) if item else None
            if rev is None:
                return None
            return rev.revision_name + (f" · {rev.customer_index}" if rev.customer_index else "")
        ids = {p.id for p in parts}
        children_map: dict = defaultdict(list)
        roots = []
        for p in parts:
            if p.parent_part_id in ids and p.parent_part_id != p.id:
                children_map[p.parent_part_id].append(p)
            else:
                roots.append(p)

        def node(p: Part, seen: frozenset) -> dict:
            item = impacted.get(p.id)
            # Cycle guard: never descend into a part already on the current path.
            seen = seen | {p.id}
            kids = [c for c in sorted(children_map.get(p.id, []), key=lambda x: x.id)
                    if c.id not in seen]
            return {
                "part_id": p.id,
                "part_number": p.part_number,
                "name": p.name,
                "part_type": p.part_type,
                "customer_part_number": p.customer_part_number,
                "item_category": p.item_category,
                "is_impacted": item is not None,
                "is_lead": bool(item and item.is_lead),
                "resulting_revision_id": item.resulting_revision_id if item else None,
                "resulting_revision_label": res_label(item),
                "resulting_revision_pending": bool(
                    item and item.resulting_revision_id in res_waiting),
                "children": [node(c, seen) for c in kids],
            }

        return {
            "tree": [node(p, frozenset()) for p in sorted(roots, key=lambda x: x.id)],
            "impacted_part_ids": sorted(impacted),
            "lead_part_id": next(
                (pid for pid, it in impacted.items() if it.is_lead), None),
        }

    @staticmethod
    async def suggest_rollups(session: AsyncSession, project_id: int,
                              part_ids: set[int]) -> set[int]:
        """Transitive BOM roll-up: parents whose display revision's BOM
        references a selected (or already-suggested) part structurally must
        revise too. Display revision = active revision, else latest."""
        rows = (await session.execute(
            select(Part.id, Part.active_revision_id)
            .where(Part.project_id == project_id))).all()
        display_rev_to_part: dict[int, int] = {}
        missing = []
        for pid, active in rows:
            if active is not None:
                display_rev_to_part[active] = pid
            else:
                missing.append(pid)
        if missing:
            latest = (await session.execute(
                select(PartRevision.part_id, func.max(PartRevision.id))
                .where(PartRevision.part_id.in_(missing))
                .group_by(PartRevision.part_id))).all()
            for pid, rid in latest:
                display_rev_to_part[rid] = pid
        if not display_rev_to_part:
            return set()
        edges = (await session.execute(
            select(PartBOMItem.child_part_id, PartBOMItem.revision_id).where(
                PartBOMItem.revision_id.in_(display_rev_to_part.keys()),
                PartBOMItem.child_part_id.is_not(None)))).all()
        parents_of: dict[int, set[int]] = defaultdict(set)
        for child_id, rev_id in edges:
            parents_of[child_id].add(display_rev_to_part[rev_id])

        suggested: set[int] = set()
        frontier = set(part_ids)
        while frontier:
            nxt: set[int] = set()
            for pid in frontier:
                for parent in parents_of.get(pid, ()):
                    if parent not in part_ids and parent not in suggested:
                        suggested.add(parent)
                        nxt.add(parent)
            frontier = nxt
        return suggested

    @staticmethod
    async def apply_impact_selection(session: AsyncSession, change: ChangeRequest,
                                     part_ids: list[int], user_id: int) -> None:
        if change.status in IMPACT_LOCKED_STATUSES:
            raise ChangeError(
                "Impact selection is locked once implementation has started")
        wanted = set(part_ids)
        valid = {pid for (pid,) in (await session.execute(
            select(Part.id).where(Part.project_id == change.project_id,
                                  Part.id.in_(wanted))))}
        unknown = sorted(wanted - valid)
        if unknown:
            raise ChangeError(f"Parts not in this project: {unknown}")
        current = {i.part_id: i for i in change.impacted_items}
        # The audit names the part by its number, not its row id.
        numbers = dict((await session.execute(
            select(Part.id, Part.part_number).where(
                Part.id.in_(wanted | set(current))))).all())
        changed = False
        # The lead names the change, so it is pinned once the change is out of
        # the door — but while it is still being captured or scoped, picking
        # the wrong lead is an ordinary mistake and must stay correctable. From
        # assessment on it is frozen: departments have been routed against it.
        lead_editable = change.status in SCOPING_STATUSES
        for pid, item in list(current.items()):
            if pid in wanted:
                continue
            if item.is_lead and not lead_editable:
                raise ChangeError(
                    "The lead item cannot be removed once assessment has started")
            if item.resulting_revision_id is not None:
                raise ChangeError(
                    f"Part {pid} already has a spawned revision and cannot be removed")
            await session.delete(item)
            await ChangeService.append_changelog(
                session, change, "impacted_removed",
                f"Impacted part {numbers.get(pid, pid)} removed via impact tree",
                user_id, old_value={"part_id": pid})
            changed = True
        for pid in sorted(wanted - set(current)):
            session.add(ChangeImpactedItem(change_id=change.id, part_id=pid,
                                           created_by=user_id))
            await ChangeService.append_changelog(
                session, change, "impacted_added",
                f"Impacted part {numbers.get(pid, pid)} added via impact tree", user_id,
                new_value={"part_id": pid})
            changed = True
        await session.flush()
        if changed:
            await ChangeService._ensure_lead(session, change, user_id)
            await ChangeService._reset_impact_confirmation(session, change, user_id)

    @staticmethod
    async def _ensure_lead(
        session: AsyncSession, change: ChangeRequest, user_id: int,
    ) -> None:
        """Guarantee a surviving impacted set still has exactly one lead.

        Dropping the lead during scoping is allowed, so something has to take
        over — the change is named after its lead, and a set with no lead has
        no name. Promotes the lowest part id, which is stable and predictable
        rather than whatever the ORM happens to return first.
        """
        await session.refresh(change, ["impacted_items"])
        items = change.impacted_items
        if not items or any(i.is_lead for i in items):
            return
        new_lead = min(items, key=lambda i: i.part_id)
        new_lead.is_lead = True
        await session.flush()
        part = await session.get(Part, new_lead.part_id)
        await ChangeService.append_changelog(
            session, change, "impacted_lead_changed",
            f"Lead item is now {part.part_number if part else new_lead.part_id}",
            user_id, new_value={"part_id": new_lead.part_id})

    @staticmethod
    async def _reset_impact_confirmation(
        session: AsyncSession, change: ChangeRequest, user_id: int,
    ) -> None:
        """Task 18: the impacted-item set changed after Development
        confirmed it - invalidate the confirmation so it must be redone."""
        if change.impact_confirmed_at is None:
            return
        from app.services.cm_switches import impact_confirm_step
        if not impact_confirm_step(change) and change.status != "scoping":
            # Switch off, past scoping: nobody confirms by hand any more, so
            # clearing the lock would leave a set nobody can lock again. The
            # edit (made by the lead, PM or an admin) keeps it locked, now on
            # the editor's name.
            change.impact_confirmed_by = user_id
            change.impact_confirmed_at = datetime.utcnow()
            await ChangeService.append_changelog(
                session, change, "impact_locked",
                "Impacted-item set changed and locked again by the editor",
                user_id)
            return
        change.impact_confirmed_by = None
        change.impact_confirmed_at = None
        await ChangeService.append_changelog(
            session, change, "impact_confirmation_reset",
            "Impact confirmation cleared - impacted-item set changed", user_id,
        )

    @staticmethod
    async def add_impacted_item(
        session: AsyncSession, change: ChangeRequest, part_id: int,
        user_id: int, *, impact_note: Optional[str] = None,
        eng_level_before: Optional[str] = None,
        is_lead: bool = False,
    ) -> ChangeImpactedItem:
        part = await session.get(Part, part_id)
        if not part or part.project_id != change.project_id:
            raise ChangeError("Part not found in this project")
        if any(i.part_id == part_id for i in change.impacted_items):
            raise ChangeError("Item already impacted")
        item = ChangeImpactedItem(
            change_id=change.id, part_id=part_id, impact_note=impact_note,
            eng_level_before=eng_level_before, created_by=user_id, is_lead=is_lead,
        )
        session.add(item)
        await session.flush()
        await ChangeService.append_changelog(
            session, change, "impacted_item_added",
            f"Added impacted item {part.part_number}", user_id,
            new_value={"part_id": part_id},
        )
        await ChangeService._reset_impact_confirmation(session, change, user_id)
        return item

    @staticmethod
    async def remove_impacted_item(
        session: AsyncSession, change: ChangeRequest, item_id: int, user_id: int,
    ) -> None:
        item = await session.get(ChangeImpactedItem, item_id)
        if not item or item.change_id != change.id:
            raise ChangeError("Impacted item not found")
        part = await session.get(Part, item.part_id)
        await session.delete(item)
        await ChangeService.append_changelog(
            session, change, "impacted_item_removed",
            f"Removed impacted item {part.part_number if part else item.part_id}",
            user_id,
            old_value={"part_id": item.part_id},
        )
        await ChangeService._reset_impact_confirmation(session, change, user_id)

    @staticmethod
    async def confirm_impact(
        session: AsyncSession, change: ChangeRequest, user_id: int,
    ) -> ChangeRequest:
        """Task 18: Development confirms the lead-proposed impacted-item
        set. Idempotent by design - re-confirming (e.g. by a different Development
        member) simply refreshes who/when; it does not error, since the set
        may legitimately be re-reviewed without having changed.

        Parked behind cm_switches.IMPACT_CONFIRM_STEP_ENABLED (2026-10-14):
        while it is off, the set locks at the scoping 'proceed' decision
        (auto_lock_impact) and this manual confirm is refused."""
        if not change.impact_confirm_step:
            raise ChangeError(
                "Development no longer confirms the impacted set by hand: it "
                "locks when the scoping meeting decides 'proceed'")
        if not change.impacted_items:
            raise ChangeError("No impacted items to confirm")
        change.impact_confirmed_by = user_id
        change.impact_confirmed_at = datetime.utcnow()
        await ChangeService.append_changelog(
            session, change, "impact_confirmed",
            "Impacted-item set confirmed by Development", user_id,
        )
        # Engineering review (spec §17): the lock opens the review; the
        # departments serving the locked parts are asked.
        from app.services.engineering_review_service import EngineeringReviewService
        await EngineeringReviewService.on_impact_locked(session, change, user_id)
        return change

    @staticmethod
    async def set_scope_definition(
        session: AsyncSession, change: ChangeRequest, user: User,
        text: Optional[str],
    ) -> ChangeRequest:
        """The project manager defines what is in scope (2026-10-14).
        Project Management members, the change lead or an admin (acts-as
        aware: an acting admin is that department, the lead right steps
        aside), while the change is captured or in scoping; read-only
        afterwards. Audited when it changes. Optional: nothing gates on it.
        Raises PermissionError (403) or ChangeError (400)."""
        from app.services.change_people import holds_lead
        from app.services.meeting_service import MeetingService
        if change.status not in ("captured", "scoping"):
            raise ChangeError(
                "The scope is defined during capture and scoping; it is read "
                "only now")
        if not (user.effective_role == "admin" or holds_lead(change, user)
                or await MeetingService.user_is_pm_member(session, user)):
            raise PermissionError(
                "Only Project Management, the change lead or an admin may "
                "define the scope")
        new = (text or "").strip() or None
        old = change.scope_definition
        if new == old:
            return change
        change.scope_definition = new
        await session.flush()
        await ChangeService.append_changelog(
            session, change, "scope_defined",
            "Scope cleared" if new is None else
            ("Scope defined" if old is None else "Scope changed"),
            user.id, field_name="scope_definition", old_value=old,
            new_value=new, notes=new)
        return change

    @staticmethod
    async def auto_lock_impact(
        session: AsyncSession, change: ChangeRequest, user_id: int, why: str,
    ) -> None:
        """Lock the impacted set as part of a decision (switch off, see
        app/services/cm_switches.py): the scoping meeting's 'proceed', or a
        mother-plant change going to approved. The decider is recorded as
        who locked it. An already locked set stays as it is; an empty set is
        refused, picked parts are still required."""
        from app.services.cm_switches import impact_confirm_step
        if impact_confirm_step(change) or change.impact_confirmed_at is not None:
            return
        if not change.impacted_items:
            raise ChangeError(
                "No impacted parts picked: pick the impacted parts on the "
                "Impacted tab before " + why)
        change.impact_confirmed_by = user_id
        change.impact_confirmed_at = datetime.utcnow()
        await ChangeService.append_changelog(
            session, change, "impact_locked",
            f"Impacted-item set locked by {why} "
            f"({len(change.impacted_items)} item(s))", user_id)

    @staticmethod
    async def user_can_confirm_impact(session: AsyncSession, user: User) -> bool:
        """Task 18's confirm-impact rule: Development membership, full stop.
        There is deliberately NO admin shortcut — locking the impacted set is
        an engineering judgement, not an administrative one, so an admin who
        needs to make it does so through acts-as (X-Acts-As-Department:
        Development), which puts their name on it as that department.

        Extracted so POST /impact/confirm (changes.py), my-tasks and the
        my-actions assembly all use the identical check."""
        from app.services.workflow_service import WorkflowService
        rd_dept = (await session.execute(
            select(Department).where(Department.name == "Development"))).scalar_one_or_none()
        if rd_dept is None:
            return False
        dept_ids = await WorkflowService.effective_department_ids(session, user)
        return rd_dept.id in dept_ids

    # Christoph 2026-10-28: the standard assessors pick the impact tree in
    # scoping too, not only Development ("add APQP, manufacturing and tooling
    # engineer to the persons that can change it").
    IMPACT_PICKERS = ("Development", "APQP", "Manufacturing Engineer", "Tool Engineer")

    @staticmethod
    async def user_can_pick_impact(session: AsyncSession, user: User) -> bool:
        """Member (acts-as aware) of a department that picks the impacted set
        in scoping. Like the confirm, no admin shortcut here: admin edits as
        run team anyway."""
        from app.services.workflow_service import WorkflowService
        ids = set((await session.execute(select(Department.id).where(
            Department.name.in_(ChangeService.IMPACT_PICKERS)))).scalars().all())
        return bool(ids & set(await WorkflowService.effective_department_ids(session, user)))

    @staticmethod
    async def _user_in_department(session: AsyncSession, user: User, department_name: str) -> bool:
        """Admin, or member of the named department. Shared by the sign-off,
        quoted-price and internal-cost-approval authz checks below."""
        if user.effective_role == "admin":
            return True
        from app.services.workflow_service import WorkflowService
        dept = (await session.execute(
            select(Department).where(Department.name == department_name))
        ).scalar_one_or_none()
        if dept is None:
            return False
        dept_ids = await WorkflowService.effective_department_ids(session, user)
        return dept.id in dept_ids

    @staticmethod
    async def user_can_start_change(session: AsyncSession, user: User) -> bool:
        """Capture is not open to everyone: a change may only be raised by an
        admin or a member of a department flagged can_start_change (Project
        Manager in the seeded data: Project Management captures, migration
        152, Christoph 2026-10-26; Sales is the customer contact). The flag
        has existed on wf_departments since migration 032."""
        if user.effective_role == "admin":
            return True
        # Nothing flagged anywhere means the org has not designated who
        # captures yet — locking every non-admin out of the entry point would
        # be worse than leaving it open. Migrations 048 / 152 flag Project
        # Manager only.
        configured = (await session.execute(
            select(func.count()).select_from(Department).where(
                Department.can_start_change.is_(True)))).scalar() or 0
        if configured == 0:
            return True
        from app.services.workflow_service import WorkflowService
        dept_ids = await WorkflowService.effective_department_ids(session, user)
        if not dept_ids:
            return False
        starter = (await session.execute(
            select(func.count()).select_from(Department).where(
                Department.id.in_(dept_ids),
                Department.can_start_change.is_(True),
            ))).scalar() or 0
        return starter > 0

    @staticmethod
    async def in_internal_starter_department(session: AsyncSession,
                                             user: User) -> bool:
        """Member of a can_start_internal_change department (P3: Development,
        Process Engineer, Tool Engineer; D1: Manufacturing Engineer). Membership only, no admin
        shortcut: it also decides that the raiser leads the change."""
        from app.services.workflow_service import WorkflowService
        dept_ids = await WorkflowService.effective_department_ids(session, user)
        if not dept_ids:
            return False
        return bool((await session.execute(
            select(func.count()).select_from(Department).where(
                Department.id.in_(dept_ids),
                Department.can_start_internal_change.is_(True),
            ))).scalar())

    @staticmethod
    async def in_starter_department(session: AsyncSession, user: User) -> bool:
        """Member of a department flagged can_start_change (Project Manager
        since migration 152): membership only, no admin and no "nothing flagged"
        shortcut. Decides the cost carrier a caller gets when it omits it."""
        from app.services.workflow_service import WorkflowService
        dept_ids = await WorkflowService.effective_department_ids(session, user)
        if not dept_ids:
            return False
        return bool((await session.execute(
            select(func.count()).select_from(Department).where(
                Department.id.in_(dept_ids),
                Department.can_start_change.is_(True),
            ))).scalar())

    @staticmethod
    async def who_starts_changes(session: AsyncSession) -> str:
        """The refusal for a caller who may start no change: names the
        departments that start customer and internal changes (P3)."""
        rows = (await session.execute(
            select(Department.name, Department.can_start_change,
                   Department.can_start_internal_change)
            .where(Department.is_active.is_(True))
            .order_by(Department.sort_order, Department.id))).all()
        # esc P3-8: departments by their team name, the verb agreeing
        team = {"Project Manager": "Project Management"}
        cust = [team.get(n, n) for n, c, _ in rows if c]
        internal = [team.get(n, n) for n, c, i in rows if i and not c]

        def verb(names):
            return "starts" if len(names) == 1 else "start"
        parts = []
        if cust:
            parts.append(f"{', '.join(cust)} {verb(cust)} customer changes")
        if internal:
            parts.append(f"{', '.join(internal)} {verb(internal)} internal changes")
        return ("Your department does not start changes: "
                + ("; ".join(parts) if parts else "only an admin may")
                + ". Ask one of them to raise it.")

    @staticmethod
    async def user_can_start_internal_change(session: AsyncSession,
                                             user: User) -> bool:
        """P3: an internal change (the plant pays, no quote) may be started
        by anyone who may start a change at all, and by the engineering
        departments flagged can_start_internal_change."""
        if await ChangeService.user_can_start_change(session, user):
            return True
        return await ChangeService.in_internal_starter_department(session, user)

    @staticmethod
    async def user_can_sign_off(session: AsyncSession, user: User, role: str) -> bool:
        """Quality & PM sign-off are department-gated: role='quality' requires
        admin or 'Quality' membership, role='pm' requires admin or 'Project
        Manager' membership."""
        dept_name = "Quality" if role == "quality" else "Project Manager"
        return await ChangeService._user_in_department(session, user, dept_name)

    @staticmethod
    async def user_can_sign_change(session: AsyncSession, user: User, role: str) -> bool:
        """The change's PM and Quality sign-offs that HARD #4 and #9 count
        (R37): real membership of the department, or an admin acting as it;
        an admin's own department rows do not count (real_member_of, R25),
        so a side is never signed with no department on the record. (SEP
        gates and form signatures keep user_can_sign_off.)"""
        dept_name = "Quality" if role == "quality" else "Project Manager"
        return await ChangeService.real_member_of(session, user, dept_name)

    @staticmethod
    async def user_can_set_quoted_price(
        session: AsyncSession, user: User, change: ChangeRequest,
    ) -> bool:
        """Quoted price is Sales territory: admin, the change lead, or a
        'Sales' department member may set it."""
        from app.services.change_people import holds_lead
        if holds_lead(change, user):
            return True
        return await ChangeService._user_in_department(session, user, "Sales")

    # Which hops belong to the quote stage. Sending the quote is Sales' own;
    # closing costing (into quoting) is shared with Project Management, who
    # run the costing phase and decide when the numbers are complete.
    QUOTE_STAGE_TRANSITIONS = {("costing", "quoting"), ("quoting", "quoted")}
    # The correction path: costing reopened from quoting, with a reason.
    COSTING_REOPEN = ("quoting", "costing")

    @staticmethod
    async def user_can_run_quote_stage(
        session: AsyncSession, user: User, change: ChangeRequest,
        to_status: str = "quoted",
    ) -> bool:
        """Who may start the offer and who may declare it sent.

        Sending (-> quoted) is the people who may set the price: admin, the
        change lead, or a Sales member (acts-as aware through
        _user_in_department). Closing costing (-> quoting) is those plus
        Project Management: the PM runs costing and says when it is done."""
        if await ChangeService.user_can_set_quoted_price(session, user, change):
            return True
        if to_status == "quoting":
            return await ChangeService._user_in_department(session, user, "Project Manager")
        return False

    @staticmethod
    async def user_can_reopen_costing(
        session: AsyncSession, user: User, change: ChangeRequest,
    ) -> bool:
        """Who may pull a change from quoting back into costing: the same
        people who may close it — PM, Sales, the change lead, admin."""
        return await ChangeService.user_can_run_quote_stage(
            session, user, change, to_status="quoting")

    @staticmethod
    async def user_can_approve_internal_costs(
        session: AsyncSession, user: User,
        change: Optional[ChangeRequest] = None,
    ) -> bool:
        """HARD #8 (P9): an engineering approver (settings.internal_approvers)
        who is not the change's raiser. No lead bypass. Until an approver is
        configured and active here: a real Project Manager member, not
        acting, or an admin acting as Project Management (still never the
        raiser)."""
        return await ChangeService.is_internal_approver(session, user, change)

    # The department that owns tools (_DOMAIN_BY_DEPARTMENT's tool domain) and
    # therefore owns what the tool produces. Named once so the weight quote and
    # the object buckets cannot drift apart.
    TOOL_DEPARTMENT = "Tool Engineer"

    @staticmethod
    async def user_can_quote_part_weight(
        session: AsyncSession, user: User,
    ) -> bool:
        """Only the people who own the tool may say what it will produce:
        admin or a 'Tool Engineer' member (acts-as aware through
        _user_in_department). No lead bypass and no PM bypass — a weight is a
        technical claim, not a coordination one, and whoever states it is the
        person the validation delta is discussed with."""
        return await ChangeService._user_in_department(
            session, user, ChangeService.TOOL_DEPARTMENT)

    @staticmethod
    async def _tool_costing_open(session: AsyncSession,
                                 change: ChangeRequest) -> bool:
        """In assessment, the Tool Engineer quotes the weight with its early
        costing (per-department pipeline): open once it submitted a
        feasible answer that owes a cost input, until it finalizes."""
        if change.status != "in_assessment":
            return False
        from app.services import early_costing
        dept_id = (await session.execute(
            select(Department.id).where(
                Department.name == ChangeService.TOOL_DEPARTMENT))).scalar()
        return (dept_id is not None
                and early_costing.costing_open_for(change, dept_id)
                and not early_costing.is_finalized(change, dept_id))

    @staticmethod
    async def set_weight_estimate(
        session: AsyncSession, change: ChangeRequest, weight_g: float,
        user: User,
    ) -> ChangeRequest:
        """Stamp the Tooling Engineer's part-weight ESTIMATE.

        Costing-phase only, like every other costing number: the estimate is an
        input to the quote, and one arriving after the quote went out would
        describe a price nobody offered. Admins are exempt from the window (the
        same exemption costing positions give them) because they fill numbers
        in on someone's behalf after the fact.

        Re-stating it overwrites — an estimate that cannot be corrected when
        the tool concept changes is worse than one that can, and every previous
        value survives in the hash-chained changelog with its author.

        weight_g=None ERASES the estimate: the engineer no longer stands behind
        the number and has no replacement yet. All three fields go with it —
        keeping a by/at stamp on an absent value would claim somebody vouched
        for nothing. Who erased it and what it was is in the changelog, which
        is where a withdrawn claim belongs.
        """
        # Christoph 2026-11-08: the shot weight change, signed (-3 g, +5 g)
        if user.effective_role != "admin" and not (
                change.status == "costing"
                or await ChangeService._tool_costing_open(session, change)):
            raise ChangeError(
                "The part weight is quoted while the change is in costing")
        if user.effective_role != "admin":
            # The weight is the Tool department's costing figure: once it
            # finalized, it reopens its costing to change it (PM still may).
            from app.services import early_costing
            from app.services.meeting_service import MeetingService
            tool_id = (await session.execute(
                select(Department.id).where(
                    Department.name == ChangeService.TOOL_DEPARTMENT))).scalar()
            if (tool_id is not None
                    and early_costing.is_finalized(change, tool_id)
                    and not await MeetingService.user_is_pm_member(session, user)):
                raise ChangeError(
                    "The Tool Engineer costing is finalized: reopen it to "
                    "change the part weight")
        old = (float(change.estimated_part_weight_g)
               if change.estimated_part_weight_g is not None else None)
        if weight_g is None:
            # Erasing an estimate that was never given changes no fact, so it
            # writes no history — the frontend clears an empty field on every
            # blur and a changelog full of those is a changelog nobody reads.
            if old is None:
                return change
            change.estimated_part_weight_g = None
            change.estimated_weight_by = None
            change.estimated_weight_at = None
            await ChangeService.append_changelog(
                session, change, "weight_estimate_cleared",
                f"Part weight estimate withdrawn (was {old:g} g)",
                user.id, field_name="estimated_part_weight_g",
                old_value={"weight_g": old}, new_value=None,
            )
            return change
        new = round(float(weight_g), 2)
        change.estimated_part_weight_g = new
        change.estimated_weight_by = user.id
        change.estimated_weight_at = datetime.utcnow()
        await ChangeService.append_changelog(
            session, change, "weight_estimated",
            f"Part weight estimated at {new:g} g"
            + (f" (was {old:g} g)" if old is not None else ""),
            user.id, field_name="estimated_part_weight_g",
            old_value={"weight_g": old} if old is not None else None,
            new_value={"weight_g": new},
        )
        return change

    # --- the scheduling block (stage 7) ------------------------------------
    # Acceptance is not a plan. Scheduling decides HOW the change reaches the
    # line — running change, or planned scrap of the bank — and Sales publishes
    # that plan to the customer. Neither act is a hard transition gate:
    # 'approved' -> 'in_implementation' stays open, and the pressure comes from
    # the my-tasks rows and the wait states derived off these columns.
    SCHEDULING_DEPARTMENT = "Logistics"  # esc P2-2: Logistics replaced Scheduling

    @staticmethod
    async def user_can_decide_bank_build(
        session: AsyncSession, user: User, change: ChangeRequest,
    ) -> bool:
        """Who may say running change vs planned scrap.

        Scheduling owns the call, but it is a coordination decision on a
        specific change rather than a technical claim, so the change lead and
        Project Management may make it too — a bank-build decision that only
        one department can enter is a decision that waits for that department's
        calendar. Admin through _user_in_department, acts-as aware."""
        from app.services.change_people import holds_lead
        if holds_lead(change, user):
            return True
        if await ChangeService._user_in_department(
                session, user, ChangeService.SCHEDULING_DEPARTMENT):
            return True
        return await ChangeService._user_in_department(
            session, user, "Project Manager")

    @staticmethod
    async def user_can_publish_bank_build(
        session: AsyncSession, user: User, change: ChangeRequest,
    ) -> bool:
        """Publishing the plan is telling the CUSTOMER, so it is the same
        people who may put a price in front of them: admin, the change lead,
        or a Sales member (user_can_set_quoted_price). Scheduling deliberately
        cannot publish its own plan — the customer conversation has one
        owner."""
        return await ChangeService.user_can_set_quoted_price(session, user, change)

    @staticmethod
    async def set_bank_build(
        session: AsyncSession, change: ChangeRequest, mode: str, user: User,
        *, note: Optional[str] = None, scrap_quote_price: Optional[float] = None,
    ) -> ChangeRequest:
        """Record the bank-build decision on an accepted change.

        planned_scrap REQUIRES a scrap quote: the customer bears the cost of
        the bank we throw away, and a scrap plan with no additional quote
        behind it is a bill nobody agreed to. running_change nulls any scrap
        price that a previous planned_scrap left behind — the two facts must
        never be readable together.

        'approved' only (admins exempt, the same exemption the costing numbers
        give them): a mode set before acceptance plans a change the customer
        has not bought, and one set later is documenting what already happened,
        which the changelog does better.

        Re-deciding overwrites, and every previous decision survives in the
        hash-chained changelog with its author. It does NOT clear the
        publication stamp: Sales published a plan, that remains true, and the
        my-tasks row for a stale publication is a judgement the frontend makes
        off plan_published_at vs bank_build_set_at.
        """
        if mode not in BANK_BUILD_MODES:
            raise ChangeError(f"Unknown bank build mode '{mode}'")
        if change.status != "approved" and user.effective_role != "admin":
            raise ChangeError(
                "The bank build is planned after acceptance, while the change "
                "is approved")
        if mode == "planned_scrap":
            if scrap_quote_price is None and change.scrap_quote_price is not None:
                # Omitted (the caller's view had the price redacted, or the
                # user did not touch it): the stored quote stands.
                scrap_quote_price = float(change.scrap_quote_price)
            if scrap_quote_price is None or scrap_quote_price <= 0:
                raise ChangeError(
                    "Planned scrap requires an additional scrap quote price: "
                    "the customer bears the scrap cost")
            price = round(float(scrap_quote_price), 2)
        else:
            # A running change scraps nothing, so there is nothing to bill.
            price = None
        old_mode = change.bank_build_mode
        old_price = (float(change.scrap_quote_price)
                     if change.scrap_quote_price is not None else None)
        change.bank_build_mode = mode
        change.bank_build_note = note
        change.scrap_quote_price = price
        change.bank_build_set_by = user.id
        change.bank_build_set_at = datetime.utcnow()
        label = ("running change" if mode == "running_change"
                 else "planned scrap")
        desc = f"Bank build decided: {label}"
        if price is not None:
            desc += f" (scrap quote {price:g})"
        if old_mode is not None and old_mode != mode:
            desc += f" — was {'running change' if old_mode == 'running_change' else 'planned scrap'}"
        await ChangeService.append_changelog(
            session, change, "bank_build_decided", desc, user.id,
            field_name="bank_build_mode",
            old_value=({"mode": old_mode, "scrap_quote_price": old_price}
                       if old_mode is not None else None),
            new_value={"mode": mode, "scrap_quote_price": price},
            notes=note,
        )
        return change

    @staticmethod
    async def publish_bank_build_plan(
        session: AsyncSession, change: ChangeRequest, user: User,
    ) -> ChangeRequest:
        """Sales stamps that the plan went to the customer.

        There must be a plan to publish — publishing before Scheduling has
        decided would promise the customer a changeover nobody has planned.
        Same 'approved' window as the decision (admins exempt).

        Idempotent in the only sense that matters: republishing refreshes the
        stamp rather than refusing, because a re-published plan is a NEWER
        plan in front of the customer, and the previous stamp is in the
        changelog where the history belongs.
        """
        from app.services import mother_plants as mp
        if mp.is_mother_plant(change):
            raise ChangeError(
                f"A change from {mp.plant_name(change)} has no customer publish: "
                f"inform {mp.plant_name(change)} instead")
        if change.status != "approved" and user.effective_role != "admin":
            raise ChangeError(
                "The bank build plan is published while the change is approved")
        if change.bank_build_mode is None:
            raise ChangeError(
                "Decide the bank build (running change or planned scrap) "
                "before publishing the plan to the customer")
        previous = change.plan_published_at
        change.plan_published_by = user.id
        change.plan_published_at = datetime.utcnow()
        await ChangeService.append_changelog(
            session, change, "bank_build_published",
            ("Bank build plan re-published to the customer"
             if previous is not None
             else "Bank build plan published to the customer"),
            user.id, field_name="plan_published_at",
            old_value={"published_at": previous.isoformat()} if previous else None,
            new_value={"published_at": change.plan_published_at.isoformat(),
                       "mode": change.bank_build_mode},
        )
        return change

    #: Where Sales records the offered changeover: until the customer has
    #: answered the offer (then Logistics plans the bank build).
    CHANGEOVER_OFFER_STATUSES = ("draft", "captured", "scoping", "in_assessment",
                                 "costing", "quoting", "quoted")

    @staticmethod
    async def set_changeover_offer(
        session: AsyncSession, change: ChangeRequest, user: User, mode: str, *,
        old_stock_parts: Optional[int] = None,
        changeover_date: Optional[date] = None, note: Optional[str] = None,
    ) -> ChangeRequest:
        """What Sales offers the customer for the old stock (Christoph
        2026-11-09): "For now Sales just offers running change or customer
        scraps ... only to tie the customer down on its decision".

        running_change | customer_scrap; parts left, changeover date and a
        note are optional. Who may: user_can_set_quoted_price (Sales, the
        change lead, admin) or a Project Management member. Not after the
        customer answered (admins exempt). bank_build_* is untouched: it is
        Logistics' plan after acceptance and may prefill from this."""
        from app.models.change import CHANGEOVER_OFFER_MODES
        if mode not in CHANGEOVER_OFFER_MODES:
            raise ChangeError(
                f"Unknown changeover '{mode}': running_change or customer_scrap")
        if (change.status not in ChangeService.CHANGEOVER_OFFER_STATUSES
                and user.effective_role != "admin"):
            raise ChangeError(
                "The changeover is offered before the customer answers the "
                f"offer, not while the change is '{change.status}'")
        if old_stock_parts is not None and old_stock_parts < 0:
            raise ChangeError("Parts left cannot be negative")
        old = ({"mode": change.changeover_offer_mode,
                "old_stock_parts": change.old_stock_parts,
                "changeover_date": (change.changeover_date.isoformat()
                                    if change.changeover_date else None)}
               if change.changeover_offer_mode is not None else None)
        change.changeover_offer_mode = mode
        change.old_stock_parts = old_stock_parts
        change.changeover_date = changeover_date
        change.changeover_offer_note = (note or "").strip() or None
        change.changeover_offer_set_by = user.id
        change.changeover_offer_set_at = datetime.utcnow()
        desc = ("Changeover offered: running change" if mode == "running_change"
                else "Changeover offered: customer scraps the old stock")
        details = []
        if old_stock_parts is not None:
            details.append(f"{old_stock_parts} parts left")
        if changeover_date is not None:
            details.append(f"changeover {changeover_date.isoformat()}")
        if details:
            desc += f" ({', '.join(details)})"
        await ChangeService.append_changelog(
            session, change, "changeover_offered", desc, user.id,
            field_name="changeover_offer_mode", old_value=old,
            new_value={"mode": mode, "old_stock_parts": old_stock_parts,
                       "changeover_date": (changeover_date.isoformat()
                                           if changeover_date else None)},
            notes=change.changeover_offer_note)
        return change

    @staticmethod
    def _action_key(a: dict) -> tuple:
        """Identity of a cockpit action / task row across the two builders:
        the kind (under the cockpit's name for it) plus what tells two rows
        of one kind apart."""
        kind = STAGE_TASK_EQUIV.get(a["kind"], a["kind"])
        return (kind, a.get("assessment_id"), a.get("issue_id"),
                a.get("escalation_id"), a.get("action_id"), a.get("concern_id"),
                a.get("deviation_id"), a.get("side"), a.get("scope_change_id"),
                a.get("department_id") if kind in (
                    "costing_input", "costing_update", "plan_feedback",
                    "info_ack", "release_check", "progress_report",
                    "validation_check", "estimate_check") else None)

    @staticmethod
    async def stage_tasks(db: AsyncSession, user: User, open_changes: list,
                          dep_ids: set) -> list[dict]:
        """The stage-responsibility rows of the task list: every open errand
        a change's stage hands this user (kickoff "Hand over to scoping",
        "Wrap up scoping", the quote, the customer response, bank build,
        costing input, progress reports, questions ...). ONE builder shared
        by GET /changes/my-tasks (all open changes) and my_actions (one
        change), so the list and the cockpit can never disagree about what
        is owed. Rows carry change identity + deadline context; the caller
        dedupes and labels. Batched lookups: a handful of queries for the
        whole list, not per change."""
        from app.services.change_people import holds_lead
        from app.services.meeting_service import MeetingService
        tasks: list[dict] = []
        if user.effective_role == "viewer":
            # read-only (auth.py refuses every write): no row it could not
            # act on, not even as the change lead (R24)
            return tasks
        dep_ids = set(dep_ids or ())

        states: dict = {}
        impl_waits: Optional[dict] = None
        impl_names: dict = {}

        async def _base(c) -> dict:
            """Shared shape: identity plus the ACTIVE deadline's context, computed
            by the service so the badge here and the badge on the change agree.
            The deadline state is read once per change, not per row (A6-09,
            R34)."""
            kind = c.active_deadline
            due = (c.release_due_date if kind == "release"
                   else c.required_by_date if kind == "quote" else None)
            if c.id not in states:
                states[c.id] = await ChangeService.deadline_state(db, c)
            state = states[c.id]
            return {
                "change_id": c.id, "change_number": c.change_number, "title": c.title,
                "project_id": c.project_id, "project_number": c.project_number,
                "project_name": c.project_name,
                "due_date": due, "overdue": state == "overdue",
            }

        can_capture = await ChangeService.user_can_start_change(db, user)
        is_pm = await MeetingService.user_is_pm(db, user)
        # Settling a concern has no admin shortcut, so the task that asks for it
        # follows membership too (MeetingService.user_is_pm_member).
        is_pm_member = await MeetingService.user_is_pm_member(db, user)
        can_confirm = await ChangeService.user_can_confirm_impact(db, user)
        in_sales = await ChangeService._user_in_department(db, user, "Sales")
        in_scheduling = await ChangeService._user_in_department(
            db, user, ChangeService.SCHEDULING_DEPARTMENT)

        # Batch the per-stage lookups once for the whole list, instead of a few
        # queries per change: departments by name, draft / latest sent offers,
        # detailed-plan presence and feedback, release-check rows.
        from app.models.change_offer import ChangeOffer
        from app.models.change_plan import ChangePlanFeedback, ChangePlanTask
        from app.models.change_validation import ChangeReleaseCheck
        from app.services import release_checklist
        from app.services.cm_labels import KICKOFF_SUPPLY
        from app.services.offer_service import EXPIRY_WARNING_DAYS, OfferService
        dept_by_name = {n: i for i, n in (await db.execute(
            select(Department.id, Department.name))).all()}

        def _ids(*statuses):
            return [c.id for c in open_changes if c.status in statuses]

        # Changes with an open validation issue (spec §12), once for the list.
        from app.models.change_validation_issue import (
            ISSUE_DONE_STATUSES, ValidationIssue,
        )
        from app.services.validation_issue_service import ValidationIssueService
        vi_ids = _ids("approved", "in_implementation", "in_validation")
        issue_change_ids = set((await db.execute(
            select(ValidationIssue.change_id).where(
                ValidationIssue.change_id.in_(vi_ids),
                ValidationIssue.status.not_in(ISSUE_DONE_STATUSES)).distinct()
        )).scalars().all()) if vi_ids else set()

        drafts: dict = {}
        latest_sent: dict = {}
        offer_ids = _ids("quoting", "quoted") if in_sales else []
        # §6-§7: a supplement out with the customer is Sales' answer to chase
        if in_sales and cm_switches.on("COMMERCIAL_V2"):
            from app.services.offer_service import SUPPLEMENT_STATUSES
            offer_ids = offer_ids + _ids(*SUPPLEMENT_STATUSES)
        if offer_ids:
            for o in (await db.execute(
                    select(ChangeOffer).where(
                        ChangeOffer.change_id.in_(offer_ids),
                        ChangeOffer.status.in_(("draft", "sent")))
                    .order_by(ChangeOffer.version))).scalars().all():
                # ordered by version: the last one per change wins
                (drafts if o.status == "draft" else latest_sent)[o.change_id] = o
        planned: set = set()
        feedback: dict = {}
        plan_work: dict = {}
        approved_ids = [c.id for c in open_changes
                        if c.status == "approved" and c.timing_validated_at is None]
        if dep_ids and approved_ids:
            planned = {cid for (cid,) in (await db.execute(
                select(ChangePlanTask.change_id).where(
                    ChangePlanTask.change_id.in_(approved_ids),
                    ChangePlanTask.plan == "detailed").distinct())).all()}
            if planned:
                for r in (await db.execute(
                        select(ChangePlanFeedback).where(
                            ChangePlanFeedback.change_id.in_(planned))
                        .order_by(ChangePlanFeedback.id))).scalars().all():
                    feedback.setdefault(r.change_id, {})[r.department_id] = r
                if cm_switches.on("RELEASE_V2"):
                    from app.services import mother_plants as _mp
                    from app.services.implementation_service import ImplementationService
                    plan_work = await ImplementationService.implementing_department_ids_many(
                        db, [c for c in open_changes if c.id in planned
                             and not _mp.is_mother_plant(c)])
        # Mother-plant side track (spec §14): open "Read and understood"
        # receipts of the caller's departments, and which changes have informed
        # anybody yet (the PM's "Send information" errand).
        from app.models.change_info import ChangeInfoReceipt
        from app.services import mother_plants as mp
        from app.services.mother_plant_service import MotherPlantService
        mp_ids = [c.id for c in open_changes if mp.is_mother_plant(c)]
        info_open = await MotherPlantService.open_receipts_for(db, mp_ids, dep_ids)
        informed_ids = set((await db.execute(
            select(ChangeInfoReceipt.change_id).where(
                ChangeInfoReceipt.change_id.in_(mp_ids)).distinct()
        )).scalars().all()) if mp_ids else set()
        informed_depts: dict = {}
        if mp_ids and approved_ids:
            for cid, did in (await db.execute(
                    select(ChangeInfoReceipt.change_id, ChangeInfoReceipt.department_id)
                    .where(ChangeInfoReceipt.change_id.in_(
                        [i for i in mp_ids if i in approved_ids])))).all():
                informed_depts.setdefault(cid, set()).add(did)
        release_rows: dict = {}
        # C7 (RELEASE_V2): a release row whose department has no real member
        # here (change_people.staffed_department_ids) is the lead's or PM's
        # to answer, so it is their task (one batched lookup for the list)
        from app.services.change_people import change_org_ids, staffed_pairs
        release_run_ids = ([c.id for c in open_changes if c.status == "in_validation"
                            and (is_pm_member or holds_lead(c, user))]
                           if cm_switches.on("RELEASE_V2") else [])
        release_orgs = await change_org_ids(db, release_run_ids)
        release_staffed = await staffed_pairs(db, set(dept_by_name.get(
            release_checklist.owner_for(k)) for k in release_checklist.CHECK_KEYS)
        ) if release_run_ids else set()
        validation_ids = _ids("in_validation") if (dep_ids or release_run_ids) else []
        if validation_ids:
            for r in (await db.execute(select(ChangeReleaseCheck).where(
                    ChangeReleaseCheck.change_id.in_(validation_ids)))).scalars().all():
                release_rows.setdefault(r.change_id, {})[r.check_key] = r

        # C1: why each held change is on hold (the latest hop to on_hold).
        hold_reason: dict = {}
        hold_ids = _ids("on_hold")
        if hold_ids:
            for cid, notes in (await db.execute(
                    select(ChangeChangelog.change_id, ChangeChangelog.notes).where(
                        ChangeChangelog.change_id.in_(hold_ids),
                        ChangeChangelog.field_name == "status",
                        ChangeChangelog.new_value == json.dumps("on_hold"))
                    .order_by(ChangeChangelog.id))).all():
                hold_reason[cid] = notes

        # a lead who cannot act is no main owner: Project Management's (R18)
        idle_lead = (await ChangeService.leadless_ids(
            db, [c for c in open_changes
                 if c.status in ("captured", "on_hold", "scoping")])
            if is_pm or can_capture else set())
        scoping_entered: Optional[dict] = None
        # spec §4: open supplier waits pause a department's costing task
        # (one query for the list)
        from app.services import supplier_wait_service as _waits
        costing_waits = (await _waits.open_by_department(
            db, [c.id for c in open_changes
                 if c.status in ("in_assessment", "costing")], "costing")
            if cm_switches.on("ASSESSMENT_V2") and dep_ids else {})
        # spec §4 [R4]: a quote came in on an estimate after the offer or
        # approval; the department compares it (one query for the list)
        pending_checks: dict[int, list] = {}
        if cm_switches.on("ASSESSMENT_V2") and dep_ids:
            from app.models.change_cost import CostingPosition as _CP
            live_ids = [c.id for c in open_changes
                        if c.status not in ("rejected", "on_hold")]
            if live_ids:
                for p in (await db.execute(select(_CP).where(
                        _CP.change_id.in_(live_ids),
                        _CP.department_id.in_(dep_ids),
                        _CP.estimate_check == "pending"))).scalars().all():
                    pending_checks.setdefault(p.change_id, []).append(p)
        # spec §4 [R4]: quotes above the estimate on changes with an open
        # price (one query for the list, R34)
        above: dict[int, list] = {}
        if cm_switches.on("ASSESSMENT_V2"):
            from app.models.change_cost import CostingPosition as _CP
            open_price = [c.id for c in open_changes if c.price_open]
            if open_price:
                for p in (await db.execute(select(_CP).where(
                        _CP.change_id.in_(open_price),
                        _CP.estimate_check == "above"))).scalars().all():
                    above.setdefault(p.change_id, []).append(p)
        # A4-03 (spec §6/§7a [R4]): the customer declined the newest version
        # past approval (a supplement, the offer after a start at risk) and
        # no Absorb is asked yet: the price is open (one query each, R34)
        declined_open: dict[int, object] = {}
        if cm_switches.on("COMMERCIAL_V2"):
            open_price = [c.id for c in open_changes if c.price_open]
            if open_price:
                from app.models.change_offer import ChangeOffer as _CO
                from app.services.cm_rules import ABSORB_RULE as _AR
                newest: dict[int, object] = {}
                for o in (await db.execute(select(_CO).where(
                        _CO.change_id.in_(open_price), _CO.sent_at.isnot(None))
                        .order_by(_CO.version))).scalars().all():
                    newest[o.change_id] = o
                asked = set((await db.execute(
                    select(ChangeTransitionDeviation.change_id).where(
                        ChangeTransitionDeviation.change_id.in_(open_price),
                        ChangeTransitionDeviation.guard_key == _AR,
                        ChangeTransitionDeviation.status == "pending"))).scalars().all())
                declined_open = {cid: o for cid, o in newest.items()
                                 if o.status == "declined" and cid not in asked}
        for c in open_changes:
            # An internal change with a lead (P3: the engineering raiser) is
            # handed over by its run team (lead, PM); Sales has no part in it.
            run_team_kickoff = (not c.customer_relevant and c.lead_id is not None
                                and not mp.is_mother_plant(c))
            # a change that flipped to customer while captured (a customer
            # index, PPAP 'yes'): its lead still owes the capture (description,
            # customer file) and keeps the row as main owner (R18)
            flipped_kickoff = (c.customer_relevant and c.customer_flip_at is not None
                               and c.lead_id is not None and not mp.is_mother_plant(c))
            # D2 (DECIDED BY CHRISTOPH 2026-10-19): Project Management owns
            # the process from capture on, and captures (2026-10-26,
            # migration 152). A customer change with a lead (the project's
            # lead PM by default) is the lead's to hand over; Sales supplies
            # the customer's facts and no longer hands over.
            lead_kickoff = (c.customer_relevant and c.lead_id is not None
                            and not mp.is_mother_plant(c))
            kickoff_mine = ((holds_lead(c, user) or is_pm) if run_team_kickoff else (
                can_capture or (is_pm and mp.is_mother_plant(c))
                # A6-04: no lead: picking one is Project Management's
                or (is_pm and c.lead_id is None)
                or (lead_kickoff and holds_lead(c, user))))
            # Sales' only part at capture: "Supply the customer's facts"
            sales_side = (lead_kickoff and not kickoff_mine
                          and (in_sales or c.sales_owner_id == user.id))
            if c.status == "captured" and (kickoff_mine or sales_side):
                # a mother-plant change is captured by Project Management;
                # with no lead yet, Project Management's part is to pick one
                pm_row = (mp.is_mother_plant(c) or run_team_kickoff or lead_kickoff
                          or (c.lead_id is None and is_pm and not in_sales))
                # A6-04 (R5, R18): no lead yet (or a lead who cannot act):
                # Project Management's row ("Assign a lead, then hand over")
                # is the one main row; Sales backs it up
                # (EarlyStageService.transition_refusal)
                pm_first = (not mp.is_mother_plant(c) and not is_pm
                            and (c.lead_id is None or c.id in idle_lead))
                missing = await ChangeService.kickoff_missing(db, c)
                # D2: the lead hands over, the Sales contact holds the
                # customer's facts; each row names the other (R5)
                supply = ""
                # review 2026-10-19: for Sales the row is "Supply the
                # customer's facts", a Sales row: the Sales contact's main
                # row (on the badge), the rest of Sales backs the contact up
                sales_supply = False
                if (lead_kickoff and c.sales_owner_id is not None
                        and c.sales_owner_id != c.lead_id
                        and set(missing) & KICKOFF_SALES_SUPPLIES):
                    if holds_lead(c, user):
                        supply = (f"{c.sales_owner_name or 'The Sales contact'} "
                                  "(Sales contact) supplies the customer's facts; "
                                  "you hand over")
                    elif c.sales_owner_id == user.id:
                        sales_supply = True
                        supply = (f"You supply the customer's facts; "
                                  f"{c.lead_name or 'the lead'} hands over")
                    elif in_sales:
                        sales_supply = True
                        supply = (f"{c.sales_owner_name or 'The Sales contact'} "
                                  "(Sales contact) supplies the customer's facts; "
                                  f"{c.lead_name or 'the lead'} hands over")
                kickoff_row = {**await _base(c), "kind": "kickoff",
                              "missing": missing,
                              **({"hint": "Assign a lead (the project's lead PM "
                                          "leads by default), then hand over "
                                          "to scoping"}
                                 if c.lead_id is None and is_pm else
                                 {"hint": "Project Management sets the lead; "
                                          "then the change goes to scoping"}
                                 if pm_first else
                                 {"hint": supply} if supply else {}),
                              # the lead hands it over; Project Management
                              # and Sales back the lead up (R5: one main per row)
                              **({"kind_label": KICKOFF_SUPPLY[0]}
                                 if sales_supply else
                                 {"main_user": (c.lead_id, c.lead_name or "")}
                                 if (run_team_kickoff or lead_kickoff)
                                 and not holds_lead(c, user)
                                 and c.id not in idle_lead else
                                 {"main_user": (None, "Project Management")}
                                 if pm_first else {}),
                              # project team: then it is PM's role, not Sales';
                              # the facts are Sales' (the contact leads them)
                              "role_department_id": (
                                  dept_by_name.get("Sales") if sales_supply else
                                  dept_by_name.get("Project Manager")
                                  if pm_row else None)}
                # Sales with nothing of the customer's owed has no row
                if kickoff_mine or sales_supply:
                    tasks.append(kickoff_row)
            elif c.status == "on_hold" and (holds_lead(c, user) or is_pm):
                # C1: a hold is the run team's to resume or cancel; the lead
                # owns it, Project Management backs up (no lead: PM's own).
                # Christoph 2026-11-02: due on the review date, not before
                from app.services import hold_review as _hr
                review = c.hold_review_date
                hold_due = _hr.due_at(review) if review else None
                tasks.append({**await _base(c), "kind": "hold_resume",
                              "reason": c.hold_reason or hold_reason.get(c.id),
                              "hold_review_date": review,
                              **({"due_date": hold_due,
                                  "overdue": hold_due < datetime.utcnow(),
                                  "hold_escalated": _hr.escalated(c)}
                                 if hold_due else {}),
                              **({"main_user": (c.lead_id, c.lead_name or "")}
                                 if c.lead_id is not None and not holds_lead(c, user)
                                 and c.id not in idle_lead else {}),
                              "role_department_id": dept_by_name.get("Project Manager")})
            elif c.status == "scoping":
                # A6-05 (spec §3 "Lead/PM"): the lead owns the wrap-up,
                # Project Management backs it up (no lead who can act: PM's);
                # a mother-plant change's next step is "Send information",
                # one row, the wrap-up only after it
                lead_here = holds_lead(c, user)
                if ((is_pm or lead_here)
                        and not (mp.is_mother_plant(c) and c.id not in informed_ids)):
                    # C33 "Not yet: waiting for 3 answers (Sales, Process)",
                    # flipping to "Ready: proceed" once nothing holds it.
                    from app.services.meeting_service import MeetingService
                    names = {i: n for n, i in dept_by_name.items()}
                    holding = MeetingService.open_blocking(c)
                    unanswered, answered = MeetingService.split_answered(holding)
                    # every hold of 'proceed' with its owner (questions,
                    # PPAP decision, the flip's Sales answer, no parts):
                    # "Ready: proceed" only when none is left
                    if scoping_entered is None:
                        # when each scoping change entered its status: the
                        # PPAP decision's due day, as the change page shows
                        # it (one grouped query for the whole list)
                        from app.models.change import ChangeChangelog as _CL
                        sc_ids = [x.id for x in open_changes if x.status == "scoping"]
                        scoping_entered = dict((await db.execute(
                            select(_CL.change_id, func.max(_CL.performed_at))
                            .where(_CL.change_id.in_(sc_ids), _CL.field_name == "status")
                            .group_by(_CL.change_id))).all()) if sc_ids else {}
                    holds = await MeetingService.proceed_holds(
                        db, c, names=names, with_text=False,
                        entered=scoping_entered.get(c.id) or c.created_at)
                    tasks.append({
                        **await _base(c), "kind": "scoping_wrapup",
                        **({"main_user": (c.lead_id, c.lead_name or "")}
                           if not lead_here and c.lead_id is not None
                           and c.id not in idle_lead else {}),
                        # None: no manual confirm (switch off), nothing owed.
                        "impact_confirmed": (c.impact_confirmed_at is not None
                                             if c.impact_confirm_step else None),
                        "has_decision": any(m.decision in ("proceed", "reject")
                                            for m in c.meetings),
                        # A2-04: an answered question waits on its asker
                        # (who settles it), not on the answering side
                        "open_questions": len(unanswered),
                        "waiting_on": MeetingService.asking_sides(unanswered, names, c),
                        "answered_questions": len(answered),
                        "settle_by": MeetingService.asking_sides(answered, names),
                        "holds": [{"key": h["key"], "owner": h["owner"]}
                                  for h in holds if h["key"] != "questions"],
                        "open_checks": len(MeetingService.open_checks(c)),
                    })
                if (can_confirm and c.impact_confirmed_at is None
                        and c.impact_confirm_step):
                    tasks.append({**await _base(c), "kind": "impact_confirm"})
                # R18 (SCOPING_V2): no impacted parts holds proceed (HARD #1)
                # and Quality's PPAP 'yes' (it picks parts of the set): the
                # lead, its owner, gets the row
                if (cm_switches.on("SCOPING_V2") and not c.impacted_items
                        and c.impact_confirmed_at is None and holds_lead(c, user)):
                    tasks.append({**await _base(c), "kind": "pick_impacted",
                                  "target_tab": "impacted"})
                # C9 (spec §1): a customer change handed over without its
                # quote deadline (a full ECR from the intake): Sales sets it
                # while the lead scopes; owed before assessment
                # A2-08: an open flip is one Sales row ("Customer
                # notification or offer?"): its 'offer needed' sets the date
                from app.services.ppap_decision_service import flip_open
                if (in_sales and c.customer_relevant and c.required_by_date is None
                        and c.flip_answer != "notification" and not flip_open(c)
                        and not mp.is_mother_plant(c)):
                    tasks.append({
                        **await _base(c), "kind": "set_quote_deadline",
                        "target_tab": "overview",
                        **({"main_user": (c.sales_owner_id, c.sales_owner_name or "")}
                           if c.sales_owner_id not in (None, user.id) else {})})

            elif (c.status == "rejected" and in_sales and c.customer_relevant
                    and c.rejection_sent_at is None):
                tasks.append({
                    **await _base(c), "kind": "send_rejection",
                    # Tells the UI which half of the job is left: write the
                    # explanation, or confirm it went out.
                    "has_letter": await ChangeService.has_rejection_letter(db, c),
                    # T6: the change's Sales contact owns it, the rest of
                    # Sales backs up
                    **({"main_user": (c.sales_owner_id, c.sales_owner_name or "")}
                       if c.sales_owner_id not in (None, user.id) else {}),
                })
            # The quoting stage IS Sales' open task: costing is wrapped up and the
            # offer has to be written from it. has_price says which half is left —
            # put a number on it, then send it (-> quoted).
            elif c.status == "quoting" and in_sales and c.customer_relevant:
                draft = drafts.get(c.id)
                tasks.append({
                    **await _base(c), "kind": "create_quote",
                    "has_price": c.quoted_price is not None,
                    # The offer document is the quote now: whether a draft exists
                    # says which half of "build and send the offer" is left.
                    "has_offer_draft": draft is not None,
                    "offer_id": draft.id if draft is not None else None,
                    "target_tab": "offer",
                    "hint": "Build and send the offer",
                })
            elif (c.status == "quoted" and in_sales and c.customer_relevant
                    and c.customer_response in (None, "pending", "negotiating")):
                # C4: still talking keeps the task, due on the next contact
                tasks.append({**await _base(c), "kind": "customer_response",
                              **({"next_contact": c.customer_next_contact}
                                 if c.customer_response == "negotiating" else {})})

            # The scheduling block. Acceptance leaves two errands in sequence:
            # Scheduling decides how the change reaches the line, then Sales tells
            # the customer what was planned. Neither is a transition gate — the
            # row IS the pressure.
            elif c.status == "approved":
                if in_scheduling and c.bank_build_mode is None:
                    tasks.append({
                        **await _base(c), "kind": "bank_build",
                        "hint": "Decide running change vs planned scrap and "
                                "outline the plan",
                    })
                # F10 (spec §7: "lead confirms in publish_plan"): the lead
                # publishes the plan; the Sales contact tells the customer
                # with it. Its row is the lead's plan_watch (advance_tasks).
                if (in_sales and c.customer_relevant and c.lead_id is None
                        and c.bank_build_mode is not None
                        and c.plan_published_at is None):
                    tasks.append({
                        **await _base(c), "kind": "publish_plan",
                        "mode": c.bank_build_mode,
                        "scrap_quote_price": c.scrap_quote_price,
                    })

            sar_open = (c.start_at_risk_approved_at is not None
                        and c.customer_response != "accepted")
            if (in_sales and c.customer_relevant and c.status != "quoted"
                    and (getattr(latest_sent.get(c.id), "kind", None) == "supplement"
                         or (sar_open and c.id in latest_sent))):
                # §6 [R4]: the customer's answer to a supplement, any status;
                # §7a: to the offer of a change started at risk
                sup = latest_sent[c.id]
                tasks.append({**await _base(c), "kind": "customer_response",
                              **({"supplement_version": sup.version}
                                 if sup.kind == "supplement" else {}),
                              "target_tab": "offer",
                              **({"next_contact": c.customer_next_contact}
                                 if c.customer_next_contact else {})})
            elif (in_sales and sar_open and c.status != "quoted"
                    and c.status in ("approved", "in_implementation", "in_validation")):
                # §7a: started at risk, no offer out: the price is open
                draft = drafts.get(c.id)
                tasks.append({**await _base(c), "kind": "create_quote",
                              "has_offer_draft": draft is not None,
                              "offer_id": draft.id if draft is not None else None,
                              "target_tab": "offer",
                              "needs_you": c.sales_owner_id in (None, user.id),
                              "hint": "Started at risk: send the offer (the price is open)"})

            # The offer is valid for 30 days from receipt: a week before it runs
            # out (or once it has) the customer has to be chased or a new
            # version sent.
            if c.status == "quoted" and in_sales and c.customer_relevant:
                offer = latest_sent.get(c.id)
                if (offer is not None and offer.valid_until is not None
                        and OfferService.days_left(offer) <= EXPIRY_WARNING_DAYS):
                    tasks.append({
                        **await _base(c), "kind": "offer_expiring",
                        "offer_id": offer.id, "version": offer.version,
                        "valid_until": offer.valid_until,
                        "days_left": OfferService.days_left(offer),
                        "target_tab": "offer",
                    })

            # Mother plant: "Read and understood" for each informed department
            # of the caller; "Send information" for the PM at scoping until
            # somebody is informed; "Inform the mother plant" once the timing is
            # validated (the customer publish does not exist here).
            if mp.is_mother_plant(c):
                for r in info_open.get(c.id, []):
                    tasks.append({
                        **await _base(c), "kind": "info_ack",
                        "department_id": r.department_id, "receipt_id": r.id,
                        "target_tab": "mother",
                        "hint": (f"Read the change from {mp.plant_name(c)} and "
                                 "confirm: read and understood"),
                    })
                if (c.status == "scoping" and c.id not in informed_ids
                        and await MotherPlantService.may_send(db, c, user)):
                    tasks.append({
                        **await _base(c), "kind": "info_send",
                        "target_tab": "mother",
                        "hint": "Send information to the team",
                    })
                if (c.status in ("approved", "in_implementation")
                        and c.timing_validated_at is not None
                        and c.plan_published_at is None
                        and await MotherPlantService.may_send(db, c, user)):
                    tasks.append({
                        **await _base(c), "kind": "inform_mother_plant",
                        "target_tab": "timing",
                        "hint": (f"Inform {mp.plant_name(c)} of the validated "
                                 "timing"),
                    })

            # The detailed plan waits on every responsible team's confirmation;
            # each unconfirmed one is that department's errand.
            # Same rule as ChangePlanService.feedback_state, on preloaded rows.
            if (c.status == "approved" and dep_ids
                    and c.timing_validated_at is None and c.id in planned):
                required = {a.department_id for a in c.assessments
                            if a.rasic_letter in BLOCKING_LETTERS}
                if cm_switches.on("RELEASE_V2") and not mp.is_mother_plant(c):
                    # §8-9: the departments with work to plan (one rule with
                    # feedback_state), on the implementing departments
                    # loaded once for the list (R34)
                    from app.services.change_plan_service import ChangePlanService
                    required = set(await ChangePlanService.required_department_ids(
                        db, c, implementing=plan_work.get(c.id, []),
                        dept_by_name=dept_by_name))
                elif mp.is_mother_plant(c):
                    # no assessments: the informed departments and Scheduling
                    required |= informed_depts.get(c.id, set())
                    required |= {dept_by_name[n] for n in ("Logistics",)
                                 if n in dept_by_name}
                else:
                    required |= {dept_by_name[n] for n in ("Logistics", "Sales")
                                 if n in dept_by_name}
                latest = feedback.get(c.id, {})
                revision = int(c.plan_revision or 0)
                # A5-03 (R37): a required department with no real member
                # here is the lead's to confirm (no lead: Project Management)
                fallback: set = set()
                from app.services.change_people import coordinates as _coord
                if cm_switches.on("RELEASE_V2") and await _coord(db, c, user, is_pm_member):
                    from app.services.change_plan_service import ChangePlanService
                    fallback = await ChangePlanService.unstaffed_feedback_ids(
                        db, c, required - dep_ids)
                    if fallback:
                        from app.services.change_people import (
                            coordinator_name, no_member_words,
                        )
                        coordinator = await coordinator_name(db, c)
                        dept_names = {i: n for n, i in dept_by_name.items()}
                for did in sorted((required & dep_ids) | fallback):
                    r = latest.get(did)
                    stale = bool(r is not None and r.plan_revision < revision)
                    if r is not None and r.verdict == "confirmed" and not stale:
                        continue
                    row = {
                        **await _base(c), "kind": "plan_feedback",
                        "department_id": did,
                        "stale": stale, "target_tab": "timing",
                        "hint": "Confirm the detailed plan or raise a concern",
                        # owed since the plan last changed (a plan edit
                        # bumps plan_revision on the change row)
                        "since": c.updated_at,
                    }
                    if did in fallback:
                        row["hint"] = (no_member_words(dept_names.get(did), coordinator)
                                       + ": confirm the detailed plan for it")
                        row["role_department_id"] = dept_by_name.get("Project Manager")
                    tasks.append(row)

            # Stage 10: open release-checklist items, per owner department.
            runs_release = c.id in release_orgs
            if c.status == "in_validation" and (dep_ids or runs_release):
                rows = release_rows.get(c.id, {})
                by_name = dept_by_name
                open_by_dept: dict = {}
                fallback: set = set()
                org = release_orgs.get(c.id)
                # N1: the rows this change asks (keys_for: an internal change
                # has no customer rows), the count the Release tab shows
                for key in release_checklist.keys_for(c, rows):
                    r = rows.get(key)
                    if r is not None and r.status in ("done", "na"):
                        continue
                    did = (r.department_id if r is not None
                           else by_name.get(release_checklist.owner_for(key)))
                    if did in dep_ids:
                        open_by_dept.setdefault(did, []).append(key)
                    elif runs_release and did is not None and not any(
                            d == did and (org is None or o == org)
                            for d, o in release_staffed):
                        open_by_dept.setdefault(did, []).append(key)
                        fallback.add(did)
                for did, keys in sorted(open_by_dept.items()):
                    row = {
                        **await _base(c), "kind": "release_check",
                        "department_id": did, "check_keys": keys,
                        "open_count": len(keys), "target_tab": "release",
                    }
                    if did in fallback:
                        # the owner has nobody here: the run team answers
                        name = next((n for n, i in by_name.items() if i == did), "")
                        from app.services.change_people import (
                            coordinator_name, no_member_words,
                        )
                        row["hint"] = (no_member_words(name, await coordinator_name(db, c))
                                       + ": answer its release items")
                        row["role_department_id"] = by_name.get("Project Manager")
                    tasks.append(row)

            # retest-s1 N6: the lead's last step before release (lessons
            # learned) is a task too, as on the change page (lessons_step)
            if (c.status == "in_validation" and c.lessons_done_at is None
                    and holds_lead(c, user)):
                tasks.append({**await _base(c), "kind": "lessons_step",
                              "label": "Record lessons learned and complete the step",
                              "target_tab": "release"})

            # Costing is a queue too: a department that called the change feasible
            # owes a number until it finalizes it. Per department (2026-10-14):
            # the task appears right after its own assessment submit, while
            # the change is still in assessment.
            if c.status in ("in_assessment", "costing") and dep_ids:
                pending = await ChangeService.costing_pending_department_ids(db, c)
                for dept_id in sorted(set(pending) & dep_ids):
                    # owed from the department's own submit, not from when
                    # the change entered its status (C20)
                    submitted = [a.submitted_at for a in c.assessments
                                 if a.department_id == dept_id and a.submitted_at]
                    wait = costing_waits.get((c.id, dept_id))
                    # A6-10: who works the department's costing (its row's owner)
                    from app.services import early_costing as _ec
                    from app.services.early_stage_service import EarlyStageService as _ESS
                    anchor = next((a for a in _ec._rows(c, dept_id)
                                   if a.verdict in _ec.COSTING_VERDICTS), None)
                    tasks.append({
                        **await _base(c), "kind": "costing_input",
                        "department_id": dept_id,
                        **({"owner_id": anchor.effective_owner_id,
                            "owner_name": anchor.effective_owner_name,
                            "owner_started": _ESS.owner_started(anchor)}
                           if anchor is not None and anchor.effective_owner_id
                           else {}),
                        "since": max(submitted, default=None),
                        # a supplier wait pauses the late clock (spec §0)
                        **({"waiting_on": wait.vendor_name,
                            "waiting_until": datetime.combine(
                                wait.expected_by, datetime.min.time()),
                            "hint": _waits.line(wait)} if wait else {}),
                    })

            # Stage 8 is a cadence, not a milestone: while the change is being
            # implemented, every implementing department owes a progress report
            # at least twice a week, and a flag raised in one of those reports is
            # Sales' errand until they take it somewhere.
            if c.status == "in_implementation":
                from app.services.implementation_service import ImplementationService
                if impl_waits is None:
                    # A6-09 (R34): the supplier waits and department names
                    # once for the list, as costing_waits
                    impl_ids = [x.id for x in open_changes
                                if x.status == "in_implementation"]
                    impl_waits = (await _waits.open_by_department(
                        db, impl_ids, "implementation")
                        if cm_switches.on("ASSESSMENT_V2") else {})
                    impl_names = dict((await db.execute(
                        select(Department.id, Department.name))).all())
                impl = await ImplementationService.state(
                    db, c, user, waits=impl_waits, names=impl_names)
                for row in impl["departments"]:
                    if row["owes_report"] and row["department_id"] in dep_ids:
                        tasks.append({
                            **await _base(c), "kind": "progress_report",
                            "department_id": row["department_id"],
                            "last_report_at": row["last_report_at"],
                            "hint": "Report progress at least twice a week",
                        })
                # "No unresolved escalation for it yet" needs no separate check:
                # at_risk_open is already false once ANY escalation (open or
                # resolved) answers the flag, so a row here means nobody has taken
                # this risk anywhere.
                flagged = [row["department_id"] for row in impl["departments"]
                           if row["at_risk_open"]]
                # D2 (2026-10-19): escalation is Project Management's: the
                # lead owns the row, Sales (who may escalate too) backs it up
                lead_here = holds_lead(c, user)
                if (in_sales or lead_here) and flagged:
                    tasks.append({
                        **await _base(c), "kind": "escalate_risk",
                        "department_ids": flagged,
                        "hint": "Take it to the customer, or escalate internally",
                        **({"main_user": (c.lead_id, c.lead_name or "")}
                           if c.lead_id is not None and not lead_here else {}),
                    })

            # Validation issues (spec §12): contain / root cause / fix actions for
            # the owner department, the route for PM / lead, the customer
            # decision and "quote the fix" for Sales, and every unacknowledged
            # escalation the caller was notified of. Same rights as the cockpit
            # (ValidationIssueService.my_actions).
            if c.id in issue_change_ids:
                for item in await ValidationIssueService.my_actions(db, c, user):
                    tasks.append({
                        **await _base(c), **item, "hint": item["label"],
                    })

            by_dept: dict[int, list] = {}
            for p in pending_checks.get(c.id, []):
                by_dept.setdefault(p.department_id, []).append(p)
            for d, ps in by_dept.items():
                tasks.append({
                    **await _base(c), "kind": "estimate_check",
                    "department_id": d,
                    "hint": "Quote vs your estimate on "
                            + ", ".join(f"'{p.label}'" for p in ps)
                            + ": within +5 % or above by how much?",
                    "since": min(p.updated_at for p in ps),
                    "target_tab": "costing",
                })

            # Spec §4 [R4]: a quote came in above the estimate an offer or
            # the internal approval was given on: one task while the price is
            # open (Sales: send a supplement or absorb; internal: the lead,
            # PM without a lead, proposes the Absorb, the approver decides
            # it through the deviation's own task). Absorb clears it.
            if c.price_open and not above.get(c.id) and c.id in declined_open:
                # A4-03: one owner and a due for the declined price (R5,
                # R18): Sales (internal: the lead) absorbs it with a reason
                # or sends a new version; 5 wd from the decline
                if ((in_sales or c.sales_owner_id == user.id) if c.customer_relevant
                        else (holds_lead(c, user)
                              or (c.lead_id is None and is_pm_member))):
                    o = declined_open[c.id]
                    tasks.append({
                        **await _base(c), "kind": "price_open",
                        "hint": f"{'Supplement' if o.kind == 'supplement' else 'Offer'} "
                                f"v{o.version} declined: absorb (reason) or send "
                                "a new version",
                        "since": o.answered_at, "target_tab": "offer",
                    })
            if c.price_open:
                from app.services import cm_labels
                over = above.get(c.id, [])
                if over:
                    mine = ((in_sales or c.sales_owner_id == user.id)
                            if c.customer_relevant else
                            (holds_lead(c, user)
                             or (c.lead_id is None and is_pm_member)))
                    # A3-05 (spec §4 [R4]): internal, in costing, the
                    # approver re-approves the new total: the row is theirs
                    # too (no amount in it, R23: an approver may lack price
                    # view; the approval card shows the cost)
                    # (withdrawn already: their internal_approval row)
                    approver = (not mine and not c.customer_relevant
                                and c.status == "costing"
                                and c.internal_approved_at is not None
                                and await ChangeService.is_internal_approver(
                                    db, user, c))
                    if approver:
                        tasks.append({
                            **await _base(c), "kind": "estimate_low",
                            "kind_label": cm_labels.TASK_KIND["estimate_low_internal"][0],
                            "hint": "Cost above the approved estimate: re-approve "
                                    "the new total or absorb (reason)",
                            "since": max((p.updated_at for p in over), default=None),
                            "target_tab": "offer", "needs_you": True,
                        })
                    if mine:
                        total = sum(p.estimate_over or 0 for p in over)
                        tasks.append({
                            **({} if c.customer_relevant else {
                                "kind_label": cm_labels.TASK_KIND[
                                    "estimate_low_internal"][0]}),
                            **await _base(c), "kind": "estimate_low",
                            # A3-05: internal, in costing the approver
                            # re-approves the new total; after approval only
                            # the Absorb is left (the approver decides it)
                            "hint": (f"Estimate low by {total:.2f}: send a "
                                     "supplement or absorb" if c.customer_relevant
                                     else f"Cost {total:.2f} above the approved "
                                     "estimate: re-approve or absorb (reason)"
                                     if c.status == "costing"
                                     else f"Cost {total:.2f} above the approved "
                                     "estimate: ask to absorb with a reason (the "
                                     "approver decides)"),
                            "since": max((p.updated_at for p in over), default=None),
                            "target_tab": "offer",
                        })

            # Stage 9's one commercial errand: the sampled part came off the scale
            # at a different weight than the quote was built on. Not tied to a
            # status — the delta stays owed whether the change is still validating
            # or went back round to implementation — and cleared by the explicit
            # acknowledgement (POST /validation/weight-ack), never by guessing at a
            # quoted_price edit that may have happened for another reason.
            if in_sales:
                from app.services.validation_service import ValidationService
                if ValidationService.weight_delta_open(c):
                    delta = ValidationService.weight_delta(c)
                    tasks.append({
                        **await _base(c), "kind": "update_quote",
                        "delta_g": delta,
                        "estimated_part_weight_g": c.estimated_part_weight_g,
                        "validated_part_weight_g": c.validated_part_weight_g,
                        "hint": f"Validated part weight is {delta:+g} g against the "
                                "estimate — update the quote or record the decision",
                        # owed since the weight was validated, not since the
                        # change entered its status (never born overdue)
                        "since": c.validated_weight_at,
                    })

            # Independent of the stage chain: a question can be waiting at any
            # live status, and it is one errand per change however many people
            # asked. The question stays the ASKING side's task (2026-10-14):
            # the asking department's members (the author, with no department),
            # plus Sales and Project Management, who may answer it too. Shown
            # with the asking department as owner. Cleared per question by
            # answering it. Same rule as MeetingService.can_answer_question.
            # The asking-side rule holds in captured/scoping only; from
            # assessment on a question is Sales' errand as it was before
            # (Sales is the customer contact relationship), one task per change.
            questions = ChangeService.unanswered_questions(c)
            # C8: a department's question for our team (not the customer or
            # a supplier) is the lead's errand, else Project Management's
            # (MeetingService._tell_question_asked told the same person).
            ours = [q for q in questions if q.answer_from == "our_team"]
            # Sales' errand: customer and supplier questions (and legacy ones
            # without a pick), never one for our team (R13)
            theirs = [q for q in questions if q.answer_from != "our_team"]
            live = c.status not in ("captured", "scoping")
            if live and cm_switches.ASKER_OWNS_QUESTION:
                # 2026-11-08: from the assessment on the asker gets the
                # answer; nobody else carries the question as a task
                ours, theirs = [], []
            if live and ours and (
                    holds_lead(c, user) or (is_pm_member and c.lead_id is None)):
                newest = ours[-1]
                tasks.append({
                    **await _base(c), "kind": "obtain_info",
                    "reason": newest.note, "question_count": len(ours),
                    "concern_id": newest.id,
                    "department_id": newest.department_id,
                    "since": newest.raised_at, "customer_copy": None,
                    # answered in the asking department's bucket
                    "target_tab": "assessments",
                })
            if live and in_sales and theirs:
                from app.services.meeting_service import MeetingService as _MS
                newest = theirs[-1]
                tasks.append({
                    **await _base(c), "kind": "obtain_info",
                    "reason": newest.note,
                    "question_count": len(theirs),
                    "concern_id": newest.id,
                    "department_id": newest.department_id,
                    "since": newest.raised_at,
                    # a customer or supplier question: the mail text to copy
                    "customer_copy": _MS.customer_copy(c, newest),
                    # C8: a question from an assessment is answered in
                    # the asking department's bucket
                    **({"target_tab": "assessments"}
                       if c.status == "in_assessment" else {}),
                })
            elif live and theirs and (is_pm_member or holds_lead(c, user)):
                # Christoph 2026-10-30: Project Management (and the lead)
                # sees the customer/supplier question too, as a support row
                # with the mail text; Sales stays the one who asks
                from app.services.meeting_service import MeetingService as _MS
                newest = theirs[-1]
                tasks.append({
                    **await _base(c), "kind": "obtain_info",
                    "reason": newest.note,
                    "question_count": len(theirs),
                    "concern_id": newest.id,
                    "department_id": newest.department_id,
                    "since": newest.raised_at,
                    "customer_copy": _MS.customer_copy(c, newest),
                    # Sales' row: the change's Sales contact, else the
                    # project's Sales responsible, is named as the main
                    "role_department_id": dept_by_name.get("Sales"),
                    **({"main_user": (c.sales_owner_id, c.sales_owner_name or "Sales")}
                       if c.sales_owner_id is not None else {}),
                    **({"target_tab": "assessments"}
                       if c.status == "in_assessment" else {}),
                })
            customer_qs =[q for q in questions if q.answer_from == "customer"]
            if not live and in_sales and customer_qs:
                # F8 (spec §0 [R4]): each customer question is a Sales task
                # with the mail copy text, the change's Sales contact's
                from app.services.meeting_service import MeetingService as _MS
                newest = customer_qs[-1]
                tasks.append({
                    **await _base(c), "kind": "obtain_info",
                    "customer_copy": _MS.customer_copy(c, newest),
                    "reason": newest.note, "question_count": len(customer_qs),
                    "concern_id": newest.id, "department_id": newest.department_id,
                    "since": newest.raised_at,
                    "role_department_id": dept_by_name.get("Sales"),
                    "asker_name": newest.raised_by_name,
                    "asking_side": "Sales",
                    **({"main_user": (c.sales_owner_id, c.sales_owner_name or "")}
                       if c.sales_owner_id not in (None, user.id) else {}),
                    "mine": c.sales_owner_id == user.id,
                })
                questions = [q for q in questions if q.answer_from != "customer"]
            if not live and questions:
                am_author = getattr(user, "acts_as_department_id", None) is None
                answerable = [
                    q for q in questions
                    if in_sales or is_pm_member
                    or (q.department_id in dep_ids if q.department_id is not None
                        else am_author and q.raised_by == user.id)]
                if answerable:
                    from app.services.meeting_service import MeetingService as _MS
                    newest = answerable[-1]
                    tasks.append({
                        **await _base(c), "kind": "obtain_info",
                        # a customer question: the mail text Sales copies
                        "customer_copy": (_MS.customer_copy(c, newest)
                                          if in_sales else None),
                        "reason": newest.note,
                        "question_count": len(answerable),
                        "concern_id": newest.id,
                        "department_id": newest.department_id,
                        "since": newest.raised_at,
                        # the owner on the row: the asking department
                        "role_department_id": newest.department_id,
                        "asker_name": newest.raised_by_name,
                        # who owns it, in words: the asking department, else
                        # the person who asked
                        "asking_side": next(
                            (n for n, i in dept_by_name.items()
                             if i == newest.department_id), None)
                        if newest.department_id is not None
                        else newest.raised_by_name,
                        # a question of your own, asked for no department
                        "mine": (newest.department_id is None and am_author
                                 and newest.raised_by == user.id),
                    })

            # The other half of the same loop: an answer is waiting on the side
            # that asked. Addressed to the person who asked and to Project
            # Management, the standing arbiter — mirroring withdraw_concern's
            # rule. A department only owns the flag (any member may close it)
            # while the change is in assessment; a scoping question's attribution
            # is a label and hands its department nothing. An answered question
            # nobody is told to review stalls exactly like an unanswered one.
            answered = ChangeService.answered_questions(c)
            if answered:
                # Under acts-as the personal requester errand steps aside with the
                # real memberships — the task list shows the department's view.
                am_requester = (getattr(user, "acts_as_department_id", None)
                                is None)
                mine = [q for q in answered
                        if is_pm_member
                        or (am_requester and q.raised_by == user.id)
                        or (c.status == "in_assessment"
                            and q.department_id is not None
                            and q.department_id in dep_ids)]
                # A3-13: an Assumed answer the caller also confirms is one
                # action (the confirm row below settles it too)
                confirm_own = {q.id for q in mine if q.confirm_open and (
                    (q.confirm_by_id == user.id and am_requester)
                    or (in_sales and q.confirm_by_id is not None
                        and q.confirm_by_id == c.sales_owner_id))}
                settle_ids = {q.id for q in mine}
                mine = [q for q in mine if q.id not in confirm_own]
                if mine:
                    newest = mine[-1]
                    tasks.append({
                        **await _base(c), "kind": "close_question",
                        "reason": newest.answer_note,
                        "question_count": len(mine),
                        "concern_id": newest.id,
                        "department_id": newest.department_id,
                        "question_note": newest.note,
                        "since": newest.answered_at,
                    })

            # C33: the confirm item of an Assumed answer, owed by the person
            # named to confirm it (default the Sales contact) by its due date,
            # in any live status: the assumption travels into the assessment
            # and the offer until it is confirmed.
            # [R3] Sales tasks show to all of Sales with the owner's name:
            # an item the Sales contact is named for shows to every Sales
            # member (any of them may confirm it, can_confirm).
            if c.status not in TERMINAL_STATUSES:
                acting = getattr(user, "acts_as_department_id", None) is not None
                settles = settle_ids if answered else set()
                for q in c.concerns:
                    if not q.confirm_open:
                        continue
                    mine = q.confirm_by_id == user.id and not acting
                    for_sales = (in_sales and q.confirm_by_id is not None
                                 and q.confirm_by_id == c.sales_owner_id)
                    if mine or for_sales:
                        due = (datetime.combine(q.confirm_due, datetime.min.time())
                               if q.confirm_due else None)
                        value = (f"{q.assumed_value}"
                                 f"{' ' + q.assumed_unit if q.assumed_unit else ''}")
                        tasks.append({
                            **await _base(c), "kind": "confirm_assumption",
                            "concern_id": q.id,
                            # A3-13: confirming it also settles the question
                            **({"kind_label": f"Confirm the assumption {value}"
                                + (f" by {q.confirm_due:%a %d %b}" if q.confirm_due else ""),
                                "settles": True} if q.id in settles else {}),
                            **({"main_user": (c.sales_owner_id, c.sales_owner_name or "")}
                               if not mine else {}),
                            "reason": (f"{q.assumed_value}"
                                       f"{' ' + q.assumed_unit if q.assumed_unit else ''}"
                                       f": {q.note}"),
                            "due_date": due,
                            "overdue": due is not None and due < datetime.utcnow(),
                            # A3-01: a check item is confirmed in its own
                            # assessment bucket (the notice leads there too);
                            # a question on the scoping tab's card
                            "target_tab": ("assessments" if q.is_check
                                           else "scoping"),
                        })

        # §6 [R3] scope change cards: the lead decides, the departments
        # re-cost, Sales revises the offer or tells the customer. One query.
        from app.services import scope_change_service as _scs
        card_rows = await _scs.cards(db, [c.id for c in open_changes
                                          if c.status in _scs.CARD_STATUSES
                                          or c.status == "released"])
        carded = {k.change_id for k in card_rows}
        free = await _scs.no_cost_ids(db, card_rows)
        by_change = {c.id: c for c in open_changes}
        for k in card_rows:
            c = by_change.get(k.change_id)
            if c is None:
                continue
            what = _scs.label(k)
            if k.status == "requested" and k.question_open:
                # step 1: missing info is a question: Sales asks the customer
                # (the mail text to copy); the lead's decide waits for it
                if in_sales:
                    tasks.append({**await _base(c), "kind": "scope_change_question",
                                  "scope_change_id": k.id,
                                  "reason": f"{what}: {k.question['text']}",
                                  "customer_copy": _scs.ScopeChangeService.customer_copy(c, k),
                                  "target_tab": "offer",
                                  "needs_you": c.sales_owner_id in (None, user.id),
                                  **({"main_user": (c.sales_owner_id, c.sales_owner_name or "")}
                                     if c.sales_owner_id not in (None, user.id) else {})})
            elif k.status == "requested" and (
                    holds_lead(c, user) or (c.lead_id is None and is_pm_member)):
                tasks.append({**await _base(c), "kind": "scope_change_decide",
                              "scope_change_id": k.id, "reason": what,
                              "needs_you": True, "target_tab": "offer",
                              "since": k.requested_at})
            elif k.status == "recosting":
                for d in sorted(set(k.department_ids or []) - set(k.departments_done or [])):
                    if d in dep_ids:
                        due = k.recost_due
                        tasks.append({**await _base(c), "kind": "costing_update",
                                      "department_id": d, "scope_change_id": k.id,
                                      "reason": what, "since": k.decided_at or k.requested_at,
                                      **({"due_date": datetime(due.year, due.month, due.day, 23, 59)}
                                         if due else {})})
            elif k.status == "ready" and in_sales:
                post = c.status != "quoted"
                tasks.append({**await _base(c), "kind": "revise_offer",
                              "scope_change_id": k.id, "reason": what,
                              "supplement": post, "target_tab": "offer",
                              "no_cost": k.id in free,
                              # the label says what the notice said (R37)
                              "kind_label": (
                                  "Scope change at no cost: confirm to the customer"
                                  if k.id in free else
                                  "Scope change re-costed: send a supplement"
                                  if post else
                                  "Scope change re-costed: revise the offer"),
                              "needs_you": c.sales_owner_id in (None, user.id),
                              **({"main_user": (c.sales_owner_id, c.sales_owner_name or "")}
                                 if c.sales_owner_id not in (None, user.id) else {})})
            elif k.status == "refused" and k.told_at is None and in_sales:
                tasks.append({**await _base(c), "kind": "scope_change_tell",
                              "scope_change_id": k.id, "reason": what,
                              "note": k.decision_note, "target_tab": "offer",
                              **({"main_user": (c.sales_owner_id, c.sales_owner_name or "")}
                                 if c.sales_owner_id not in (None, user.id) else {})})

        # Post-quote scope change (spec §16): costing reopens for the affected
        # departments only, until a newer offer or an approved deviation covers it.
        if dep_ids:
            from app.services.early_stage_service import EarlyStageService as _ES
            for c in open_changes:
                if c.id in carded:
                    continue      # the cards carry the rows (above)
                mine_depts = set(c.scope_change_department_ids or []) & dep_ids
                if not (c.scope_changed_after_quote and mine_depts):
                    continue
                state = await _ES.scope_change_state(db, c)
                if state and not state["covered"]:
                    for d in sorted(mine_depts):
                        tasks.append({**await _base(c), "kind": "costing_update",
                                      "department_id": d,
                                      "reason": c.scope_change_reason,
                                      "since": c.scope_changed_at})

        # C3: the move-forward steps nobody saw in the list before.
        tasks += await ChangeService._move_forward_tasks(
            db, user, open_changes, dep_ids, _base)
        return tasks

    # ------------------------------------------------------------------
    # §11 close (RELEASE_V2)
    # ------------------------------------------------------------------
    @staticmethod
    def achieved_owed(change: ChangeRequest) -> bool:
        """An internal change with a target closes with what it achieved."""
        from app.services import cm_switches
        return (cm_switches.on("RELEASE_V2") and not change.customer_relevant
                and change.target_value is not None and change.achieved_value is None
                and change.status in ("released", "in_validation"))

    @staticmethod
    def achieved_missing_text(change: ChangeRequest) -> str:
        unit = f" {change.problem_unit}" if change.problem_unit else ""
        return (f"Achieved value not entered (target {change.target_value:g}{unit}"
                + (f", was {change.problem_value:g}{unit}" if change.problem_value is not None else "")
                + ")")

    @staticmethod
    async def record_achieved(session: AsyncSession, change: ChangeRequest,
                              value, ref: Optional[str], user) -> ChangeRequest:
        """§11: what an internal change achieved, beside its target, with
        where the number comes from. The lead, Project Management or an
        admin, from validation until the change is closed."""
        from app.services.change_people import holds_lead
        from app.services.cm_rules import reference_refusal
        if not (user.effective_role == "admin" or holds_lead(change, user)
                or await ChangeService._user_in_department(session, user, "Project Manager")):
            raise PermissionError("The lead, Project Management or an admin records "
                                  "the achieved value")
        if change.customer_relevant:
            raise ChangeError("The achieved value is asked of internal changes "
                              "(beside their target)")
        if change.status not in ("in_validation", "released"):
            raise ChangeError("The achieved value is recorded in validation or "
                              "once released, before the change is closed")
        try:
            value = float(value)
        except (TypeError, ValueError):
            raise ChangeError("The achieved value is a number")
        if value != value or value in (float("inf"), float("-inf")):
            raise ChangeError("The achieved value is a number")
        why = reference_refusal(ref, "Where the achieved number comes from",
                                "measuring report MR-2026-130 or SPC chart line 4")
        if why:
            raise ChangeError(why)
        old = change.achieved_value
        change.achieved_value = round(value, 4)
        change.achieved_ref = ref.strip()[:255]
        change.achieved_by = user.id
        change.achieved_at = datetime.utcnow()
        await session.flush()
        unit = f" {change.problem_unit}" if change.problem_unit else ""
        await ChangeService.append_changelog(
            session, change, "achieved_recorded",
            f"Achieved {change.achieved_value:g}{unit} (target "
            f"{change.target_value if change.target_value is not None else '-'}{unit})",
            user.id, field_name="achieved_value",
            old_value={"value": old} if old is not None else None,
            new_value={"value": change.achieved_value, "target": change.target_value,
                       "unit": change.problem_unit}, notes=change.achieved_ref)
        return change

    @staticmethod
    async def notify_closed(session: AsyncSession, change: ChangeRequest,
                            user_id: int) -> int:
        """§11 (RELEASE_V2): closing tells the Sales contact (internal: the
        lead) and Process when Process was on the change (an assessment or
        implementing work: involved people only); once per change, never
        the closer."""
        from app.services import cm_switches
        if not cm_switches.on("RELEASE_V2"):
            return 0
        from app.services.change_people import department_members_of_change_org
        from app.services.notification_service import NotificationService
        users: set = set()
        owner = change.sales_owner_id if change.customer_relevant else change.lead_id
        if owner:
            users.add(owner)
        process = (await session.execute(select(Department.id).where(
            Department.name == "Process Engineer"))).scalar_one_or_none()
        if process is not None:
            from app.services.implementation_service import ImplementationService
            involved = (await session.execute(select(ChangeAssessment.id).where(
                ChangeAssessment.change_id == change.id,
                ChangeAssessment.department_id == process).limit(1))).first() is not None
            if not involved:
                involved = process in await ImplementationService.implementing_department_ids(
                    session, change)
            if involved:
                from app.services.change_people import team_owner_ids
                users |= set(await team_owner_ids(session, change.project_id, [process]))
        users.discard(user_id)
        body = f"'{change.title}' is closed."
        if change.achieved_value is not None:
            unit = f" {change.problem_unit}" if change.problem_unit else ""
            body += (f" Achieved {change.achieved_value:g}{unit}"
                     + (f" (target {change.target_value:g}{unit})"
                        if change.target_value is not None else "") + ".")
        return await NotificationService.notify_once(
            session, sorted(users), kind="change_closed",
            subject_key=f"chg:{change.id}:closed",
            title=f"Closed: {change.change_number}"[:255], body=body,
            link=f"/changes/{change.id}?tab=release")

    @staticmethod
    async def notify_handover_and_end(session: AsyncSession, change: ChangeRequest,
                                      old: str, to_status: str, user_id: int) -> int:
        """T6/T17/T19 (test 2026-10-26, R18/R33): a stage event that hands
        work to someone tells them once; an end tells the people involved.
        - captured -> scoping: the lead (scoping) and the Sales contact;
        - -> rejected (customer change): the Sales contact owes the letter;
        - -> cancelled / rejected / closed from rejected: the lead, the Sales
          contact, the raiser and the project-team owners of the departments
          that assessed; open cancel votes are closed with the change.
        Never the actor."""
        from app.services.notification_service import NotificationService
        link = f"/changes/{change.id}"
        n = 0
        if old == "captured" and to_status == "scoping":
            ids = [i for i in (change.lead_id, change.sales_owner_id)
                   if i is not None and i != user_id]
            n += await NotificationService.notify_once(
                session, ids, kind="task_new", subject_key=f"chg:{change.id}:handover",
                title=f"Handed over for scoping: {change.change_number}"[:200],
                body=f"'{change.title}': decide parts, who assesses and go / no-go.",
                link=f"{link}?tab=scoping")
        voters: set[int] = set()
        if to_status in ("cancelled", "rejected"):
            for c in (await session.execute(select(ChangeConcern).where(
                    ChangeConcern.change_id == change.id,
                    ChangeConcern.kind == "reject_proposal"))).scalars().all():
                if c.is_open:
                    # T19 / N11: who proposed it hears how it ended
                    if c.raised_by is not None:
                        voters.add(c.raised_by)
                    c.withdrawn_at = datetime.utcnow()
                    c.withdrawn_by = user_id
                    c.settled_as = "pm"
                    c.resolution_note = f"Change {to_status}"
            await session.flush()
        if to_status == "rejected" and change.customer_relevant \
                and change.sales_owner_id not in (None, user_id):
            n += await NotificationService.notify_once(
                session, [change.sales_owner_id], kind="task_new",
                subject_key=f"chg:{change.id}:send_rejection",
                title=f"Send the rejection letter: {change.change_number}"[:200],
                body=(change.rejection_reason or "The change is rejected")
                + ": attach the letter sent to the customer, then confirm it went out.",
                link=link)
        if to_status in ("cancelled", "rejected") or (
                to_status == "closed" and old == "rejected"):
            from app.services.change_people import team_owner_ids
            ids = {i for i in (change.lead_id, change.sales_owner_id, change.raised_by)
                   if i is not None} | voters
            ids |= set(await team_owner_ids(
                session, change.project_id,
                set((await session.execute(select(ChangeAssessment.department_id).where(
                    ChangeAssessment.change_id == change.id,
                    ChangeAssessment.submitted_at.is_not(None)))).scalars().all())))
            ids.discard(user_id)
            if to_status == "rejected" and change.customer_relevant:
                ids.discard(change.sales_owner_id)   # told above, with the task
            why = (change.cancellation_reason if to_status == "cancelled"
                   else change.rejection_reason)
            word = {"cancelled": "Cancelled", "rejected": "Rejected"}.get(to_status, "Closed")
            n += await NotificationService.notify_once(
                session, sorted(ids), kind="change_ended",
                subject_key=f"chg:{change.id}:{to_status}",
                title=f"{word}: {change.change_number}"[:200],
                body=f"'{change.title}' is {to_status}" + (f": {why}" if why else "."),
                link=link)
        return n

    @staticmethod
    async def notify_stage_entered(session: AsyncSession, change: ChangeRequest,
                                   to_status: str) -> int:
        """C3 (switch RELEASE_V2): entering implementation or validation
        tells the departments doing the work (the ones that priced it), once
        per change and stage. Involved people only, routed by the project
        team like every department notice."""
        from app.services import cm_switches
        if not cm_switches.on("RELEASE_V2"):
            return 0
        from app.services.implementation_service import ImplementationService
        from app.services.notification_service import NotificationService
        dept_ids = await ImplementationService.implementing_department_ids(session, change)
        if not change.customer_relevant and dept_ids:
            # T7 retest: on an internal change the lead holds PM's part and
            # there is no customer: PM and Sales are not told the stage
            skip = set((await session.execute(select(Department.id).where(
                Department.name.in_(("Project Manager", "Sales"))))).scalars().all())
            dept_ids = [d for d in dept_ids if d not in skip]
        if not dept_ids:
            return 0
        if to_status == "in_implementation":
            title = f"Implementation starts: {change.change_number}"
            body = (f"'{change.title}' is approved and in implementation. Do your "
                    "plan blocks and report progress twice a week.")
        else:
            title = f"Validation starts: {change.change_number}"
            body = (f"'{change.title}' is in validation. Record your department's "
                    "validation checks on the Release tab.")
        return await NotificationService.notify_team(
            session, change.project_id, dept_ids, title=title, body=body,
            link=f"/changes/{change.id}?tab="
                 + ("implementation" if to_status == "in_implementation" else "release"),
            kind="stage_entered", subject_key=f"chg:{change.id}:{to_status}")

    @staticmethod
    def deviation_label(dev) -> str:
        from app.services.cm_rules import ABSORB_RULE, rule_label
        if dev.guard_key == ABSORB_RULE:
            return f"Decide Absorb #{dev.id}"
        if dev.guard_key:
            return f"Decide override #{dev.id}: {rule_label(dev.guard_key)}"
        return f"Decide override #{dev.id}"

    #: Statuses whose onward hop is the run team's (C1) and has no stage row
    #: of its own: the 'Ready: move on' task once nothing holds it.
    ADVANCE_STATUSES = ("in_assessment", "costing", "quoted", "approved",
                        "in_implementation", "in_validation", "released")

    @staticmethod
    async def _move_forward_tasks(db: AsyncSession, user: User, open_changes: list,
                                  dep_ids: set, base) -> list[dict]:
        """C3 (spec §0 My Tasks): every next step is somebody's task.
        - deviation_decision: an override or Absorb this user may decide
          (deviation_decide_refusal, the decide endpoint's own rule);
        - sign_off: PM / Quality sign-off owed for the latest offer (from
          acceptance on; HARD #4 / #9), never to the other side's signer;
        - internal_approval: an internal change's costing is finalized and
          waits on this approver (HARD #8, never the raiser);
        - validation_check: this user's implementing department still has
          open validation checks;
        - advance: the run team's onward hop once nothing holds it (the
          lead; Project Management when the change has no lead).
        Rows the user decides carry needs_you (the "Needs you" group)."""
        from app.services import mother_plants as mp
        from app.services.change_people import holds_lead
        out: list[dict] = []
        if not open_changes or user.effective_role == "viewer":
            return out        # read-only: decides and moves nothing (R24)
        is_pm_member = await ChangeService.member_of(db, user, "Project Manager")
        is_quality = await ChangeService.member_of(db, user, "Quality")
        # the sign-offs and the HARD #8 fallback: an admin's own department
        # rows do not count (user_can_sign_change / is_internal_approver)
        from app.services.change_people import hard3_blind
        signs_pm = is_pm_member and not hard3_blind(user)
        signs_quality = is_quality and not hard3_blind(user)
        from app.services import cm_switches
        from app.services.cm_rules import ABSORB_RULE
        # HARD #7 (SCOPING_V2): Quality's ppap_decision on an internal change
        # in scoping ("Needs you"), and the Sales answer to a customer flip
        # (all of Sales, the owner named).
        if cm_switches.on("SCOPING_V2"):
            # §1: rechecks, the lead's new-index question, Sales' deadline one
            from app.services.index_followup_service import IndexFollowupService
            out += await IndexFollowupService.task_rows(db, user, open_changes,
                                                        dep_ids, base)
            # §3 urgent: the need-by is not realistic: Sales tells the customer
            from app.services import capture_rules
            tell = [c for c in open_changes if capture_rules.need_by_open(c)]
            if tell and await ChangeService.member_of(db, user, "Sales"):
                for c in tell:
                    out.append({
                        **await base(c), "kind": "need_by_tell",
                        "target_tab": "overview", "since": c.need_by_checked_at,
                        "reason": c.need_by_check,
                        **({"main_user": (c.sales_owner_id, c.sales_owner_name or "")}
                           if c.sales_owner_id not in (None, user.id) else {}),
                    })
            from app.services import ppap_decision_service as ppap
            is_sales = None
            for c in open_changes:
                if (is_quality and c.status == "scoping" and ppap.applies(c)
                        and c.ppap_decision is None):
                    out.append({**await base(c), "kind": "ppap_decision",
                                "target_tab": "scoping", "needs_you": True})
                if ppap.flip_open(c):
                    if is_sales is None:
                        is_sales = await ChangeService.member_of(db, user, "Sales")
                    if is_sales:
                        out.append({
                            **await base(c), "kind": "customer_flip",
                            "target_tab": "scoping", "since": c.customer_flip_at,
                            "reason": c.customer_flip_reason,
                            **({"main_user": (c.sales_owner_id, c.sales_owner_name or "")}
                               if c.sales_owner_id not in (None, user.id) else {}),
                        })
        for c in open_changes:
            for dev in c.transition_deviations:
                if dev.status != "pending":
                    continue
                if await ChangeService.deviation_decide_refusal(db, c, dev, user):
                    continue
                out.append({
                    **await base(c), "kind": "deviation_decision",
                    "deviation_id": dev.id, "label": ChangeService.deviation_label(dev),
                    "to_status": dev.to_status,
                    # an Absorb's note is price talk: read it on the change
                    **({} if dev.guard_key == ABSORB_RULE else {"reason": dev.reason}),
                    "target_tab": "overview", "needs_you": True,
                    "since": dev.proposed_at,
                })

        # The two holds of closing the assessment that no other row names
        # (R18): a pending routing change (its decider, as the notice and
        # user_can_decide_deviation pick it: the lead, else Project
        # Management members who filed none of it) and a 'not feasible'
        # answer (the run team decides: override, reroute or reject).
        judged = [c for c in open_changes if c.status in ("in_assessment", "costing")]
        if judged:
            from app.models.change import ChangeRouting
            from app.services.change_routing_service import _pending_proposers
            idle = await ChangeService.leadless_ids(db, judged)
            dept_names: Optional[dict] = None
            for c in judged:
                routing = c.routing
                if routing is not None and routing.deviation_status == "pending_approval":
                    who = await _pending_proposers(db, routing)
                    lead_free = c.lead_id is not None and c.lead_id not in who
                    if user.id not in who and (
                            (holds_lead(c, user) if lead_free and c.id not in idle
                             else is_pm_member)):
                        out.append({
                            **await base(c), "kind": "routing_deviation_decision",
                            "label": "Decide added department",
                            "target_tab": "assessments", "needs_you": True,
                            "since": routing.updated_at,
                        })
                no = [a for a in c.assessments if a.verdict == "not_feasible"]
                to = ChangeService.next_step_target(c)
                if not no or any(d.guard_key == "not_feasible" and d.to_status == to
                                 and d.status in ("pending", "approved")
                                 for d in c.transition_deviations):
                    continue
                if not (holds_lead(c, user) or (c.id in idle and is_pm_member)):
                    continue
                if dept_names is None:
                    dept_names = dict((await db.execute(
                        select(Department.id, Department.name))).all())
                names = sorted({dept_names.get(a.department_id, "A department")
                                for a in no})
                out.append({
                    **await base(c), "kind": "not_feasible",
                    "departments": names, "target_tab": "overview",
                    "hint": (f"{', '.join(names)} says not feasible: decide: "
                             "override, reroute or reject"),
                    "since": max((a.submitted_at for a in no if a.submitted_at),
                                 default=None),
                })

        # Sign-offs mirror the gates (R24/R30): bound to the latest offer
        # with COMMERCIAL_V2 (HARD #4), a missing signature only without it;
        # after approval only while RELEASE_V2 holds them at release (#9).
        # Only where the gate is live and the screen offers the sign button
        # (R5): quoted after the customer's yes (the Offer tab, Why blocked)
        # and in_validation (Why blocked's release row). A signature owed
        # in approved / in_implementation turns into a row at validation.
        release_rule = cm_switches.on("RELEASE_V2")
        bound = cm_switches.on("COMMERCIAL_V2")

        def _signable(c) -> bool:
            if (not c.customer_relevant or mp.is_mother_plant(c)
                    or getattr(c, "origin", None) == "engineering_review"):
                return False
            if c.status == "quoted":
                return c.customer_response == "accepted"
            if bound and release_rule and c.status in ("approved", "in_implementation"):
                # §7: an accepted supplement asks the signers again at once;
                # §7a: a start at risk asks for both signatures at once
                return (c.pm_signed_by is not None or c.quality_signed_by is not None
                        or c.start_at_risk_approved_at is not None)
            return release_rule and c.status == "in_validation"
        signable = [c for c in open_changes if _signable(c)] \
            if (signs_pm or signs_quality) else []
        sent_by: dict = {}
        if signable:
            from app.models.change_offer import ChangeOffer
            for o in (await db.execute(
                    select(ChangeOffer).where(
                        ChangeOffer.change_id.in_([c.id for c in signable]),
                        ChangeOffer.sent_at.isnot(None))
                    .order_by(ChangeOffer.version))).scalars().all():
                sent_by.setdefault(o.change_id, []).append(o)
        for c in signable:
            # A4-02: the version the signature must cover, not merely the
            # newest sent (a declined or a still-open supplement is not it)
            latest = ChangeService.signoff_target(sent_by.get(c.id, []))
            if bound or c.status != "quoted":
                sides, latest = await ChangeService.signoff_sides_missing(
                    db, c, latest=latest)
            else:
                sides = [side for side, by in (("pm", c.pm_signed_by),
                                               ("quality", c.quality_signed_by))
                         if by is None and side in cm_switches.signoff_sides()]
            if c.status in ("approved", "in_implementation"):
                sides = ChangeService.resign_sides(c, sides, latest)
            for side in sides:
                if not (signs_pm if side == "pm" else signs_quality):
                    continue
                other = c.quality_signed_by if side == "pm" else c.pm_signed_by
                if other == user.id:
                    continue      # 4-eyes: the other side's signer
                # owed since the customer's yes, or since the newer offer
                # it must be signed for went out (a re-sign); at validation
                # not before the change got there (annotate_tasks)
                since = max((t for t in (c.customer_response_at,
                                         getattr(latest, "sent_at", None))
                             if t is not None), default=None)
                row = {
                    **await base(c), "kind": "sign_off", "side": side,
                    "offer_version": latest.version if latest is not None else None,
                    "target_tab": "overview", "needs_you": True,
                    "since": since,
                }
                if side == "pm" and bound:
                    # spec §7 [R3]: the PM task starts with the total, the
                    # margin delta and the unconfirmed Assumed answers
                    row.update(await ChangeService._pm_signoff_brief(
                        db, c, latest, sent=sent_by.get(c.id, [])))
                out.append(row)

        # HARD #8: the approver list is read once for the whole list
        internal = [c for c in open_changes
                    if not c.customer_relevant and c.status in ("costing", "quoted")
                    and c.internal_approved_at is None]
        if internal:
            from app.services.change_people import is_acting
            approvers = await ChangeService._writers(
                db, await ChangeService.internal_approver_users(db))
            for c in internal:
                if c.raised_by == user.id:
                    continue
                mine = [u for u in approvers if u.id != c.raised_by]
                # is_internal_approver's rule on the list read once
                if not (any(u.id == user.id for u in mine) and not is_acting(user)
                        if mine else signs_pm):
                    continue
                if (c.status == "costing" and cm_switches.on("ASSESSMENT_V2")
                        and await ChangeService.costing_pending_department_ids(db, c)):
                    continue      # C5: approval waits on the departments' costing
                out.append({**await base(c), "kind": "internal_approval",
                            "target_tab": "offer", "needs_you": True,
                            # owed since the last department finalized
                            "since": ChangeService._last_costing_finalized(c)})

        # §7a start at risk: Quality's line, then the PM member's approval
        # (never the asker), both "Needs you"
        if cm_switches.on("START_AT_RISK"):
            from app.services import start_at_risk_service as _sar
            for c in open_changes:
                if (c.start_at_risk_requested_at is None
                        or c.start_at_risk_approved_at is not None
                        or _sar.refusal(c) is not None):
                    continue      # nothing to decide (e.g. the customer accepted)
                if c.start_at_risk_quality_note is None:
                    if is_quality:
                        out.append({**await base(c), "kind": "start_at_risk_quality",
                                    "target_tab": "offer", "needs_you": True,
                                    "reason": c.start_at_risk_evidence,
                                    "since": c.start_at_risk_requested_at})
                elif (is_pm_member and user.id != c.start_at_risk_requested_by
                      and user.id != c.start_at_risk_quality_by):
                    # A4-06: approve() refuses Quality's line writer (4-eyes)
                    out.append({**await base(c), "kind": "start_at_risk_approve",
                                "target_tab": "offer", "needs_you": True,
                                "reason": c.start_at_risk_quality_note,
                                "since": c.start_at_risk_quality_at})

        validating = [c for c in open_changes if c.status == "in_validation"]
        if dep_ids and validating:
            from app.models.change_validation import ValidationCheck
            from app.services.validation_service import ValidationService
            answered: dict = {}
            for cid, did, key in (await db.execute(
                    select(ValidationCheck.change_id, ValidationCheck.department_id,
                           ValidationCheck.check_key).where(
                        ValidationCheck.change_id.in_([c.id for c in validating]),
                        ValidationCheck.status.in_(("passed", "failed"))))).all():
                answered.setdefault((cid, did), set()).add(key)
            names = dict((await db.execute(select(Department.id, Department.name))).all())
            from app.services.change_people import (
                coordinates, coordinator_name, no_member_words, staffed_department_ids,
            )
            for c in validating:
                # P2-5: an R department's own-work check counts too
                owed_keys = await ValidationService.owed_keys(db, c)
                implementing = set(owed_keys)
                # A5-04 a (R37): a department with no real member here is
                # the lead's to answer (no lead: Project Management), with
                # its own row
                fallback: set = set()
                if cm_switches.on("RELEASE_V2") and implementing - dep_ids \
                        and await coordinates(db, c, user, is_pm_member):
                    rest = implementing - dep_ids
                    fallback = rest - await staffed_department_ids(db, c, rest)
                for did in sorted((implementing & dep_ids) | fallback):
                    open_keys = [k for k in owed_keys.get(did, [])
                                 if k not in answered.get((c.id, did), set())]
                    if open_keys:
                        row = {**await base(c), "kind": "validation_check",
                               "department_id": did, "open_count": len(open_keys),
                               "target_tab": "release"}
                        if did in fallback:
                            row["reason"] = (no_member_words(
                                names.get(did), await coordinator_name(db, c))
                                + ": answer its checks")
                            row["role_department_id"] = next(
                                (i for i, n in names.items() if n == "Project Manager"), None)
                        out.append(row)
        if validating and cm_switches.on("RELEASE_V2") \
                and user.effective_role != "admin":
            # A5-02 / D5: a PASS against the measurer's own limits waits on
            # APQP's confirm (no other APQP member here: the lead, then PM)
            from app.models.change_validation import ValidationCheck
            from app.services import validation_checklist as catalog
            from app.services.validation_service import (
                LIMITS_CONFIRMER_DEPARTMENT, ValidationService,
            )
            from app.services.change_people import coordinator_name
            pend = (await db.execute(select(ValidationCheck).where(
                ValidationCheck.change_id.in_([c.id for c in validating]),
                ValidationCheck.status == "passed",
                ValidationCheck.lower_limit.is_not(None),
                ValidationCheck.limits_confirmed_at.is_(None)))).scalars().all()
            if pend:
                names = dict((await db.execute(select(Department.id, Department.name))).all())
                setters = await ValidationService._names(db, [r.limits_set_by for r in pend])
                by_change = {c.id: c for c in validating}
                # who confirms depends on who set the limits (D5: APQP's only
                # member measured -> the lead and PM), so per (change, setter)
                confirmers: dict = {}
                for r in sorted(pend, key=lambda r: (r.change_id, r.id)):
                    if r.limits_set_by == user.id:
                        continue
                    c = by_change[r.change_id]
                    key = (r.change_id, r.limits_set_by)
                    if key not in confirmers:
                        confirmers[key] = await ValidationService.limits_confirmers(
                            db, c, r.limits_set_by)
                    staffed, ids = confirmers[key]
                    if user.id not in ids:
                        continue
                    dept = names.get(r.department_id)
                    out.append({
                        **await base(c), "kind": "validation_check",
                        "department_id": r.department_id, "needs_you": True,
                        "target_tab": "release",
                        "reason": (
                            f"Confirm the limits of {catalog.label_for(r.check_key, dept)} "
                            f"({dept}): {float(r.lower_limit):g}-{float(r.upper_limit):g}"
                            f" set by {setters.get(r.limits_set_by) or 'the measurer'}"
                            + ("" if staffed else
                               f"; {LIMITS_CONFIRMER_DEPARTMENT} has no other member "
                               f"here: {await coordinator_name(db, c)} coordinates")),
                        "since": r.checked_at})

        out += await ChangeService.advance_tasks(db, user, open_changes, base,
                                                 is_pm_member=is_pm_member)
        return out

    @staticmethod
    async def advance_tasks(db: AsyncSession, user: User, changes: list, base,
                            *, is_pm_member: Optional[bool] = None) -> list[dict]:
        """C3: "Ready: move it on" for the run team (the lead; Project
        Management when the change has no lead, or a lead who cannot act:
        read-only or inactive, R18) once next_step_missing lists nothing
        that holds the onward hop."""
        from app.services.change_people import holds_lead
        if user.effective_role == "viewer":
            return []         # a read-only lead: the hop would be refused (R24)
        if is_pm_member is None:
            is_pm_member = await ChangeService.member_of(db, user, "Project Manager")
        # Christoph 2026-11-09: assessment & costing moves on by itself, no
        # "Ready: move it on" for those hops (services/auto_advance)
        from app.services import auto_advance
        cand = [c for c in changes
                if c.status in ChangeService.ADVANCE_STATUSES
                and not (auto_advance.applies(c) and auto_advance.target(c) is not None)
                and (not ChangeService._advance_held(c) or c.status == "approved")]
        orphaned: set = set()
        if is_pm_member:
            orphaned = await ChangeService.leadless_ids(
                db, [c for c in cand if not holds_lead(c, user)])
        mine = [c for c in cand if holds_lead(c, user) or c.id in orphaned]
        # F14: the project team's named PM backup sees the lead's onward step
        # as backup (it turns theirs once late), as on scoping
        backing: set = set()
        if is_pm_member:
            from app.services.project_team_service import _pair
            pm_id = (await db.execute(select(Department.id).where(
                Department.name == "Project Manager"))).scalar_one_or_none()
            for c in cand:
                if c in mine or c.lead_id is None:
                    continue
                _resp, backup = await _pair(db, c.project_id, pm_id)
                if backup is not None and backup[0] == user.id:
                    backing.add(c.id)
            mine += [c for c in cand if c.id in backing]
        if not mine:
            return []
        # A6-05 (R5, R18): an approved change waits on the bank build, the
        # plan and the teams' confirmation; its lead watches who owes the
        # next step instead of having no row at all
        out = []
        approved = [c.id for c in mine if c.status == "approved"]
        planned: set = set()
        if approved:
            from app.models.change_plan import ChangePlanTask
            planned = set((await db.execute(
                select(ChangePlanTask.change_id).where(
                    ChangePlanTask.change_id.in_(approved),
                    ChangePlanTask.plan == "detailed").distinct())).scalars().all())
        for c in [c for c in mine if c.status == "approved"]:
            waiting = ChangeService._approved_waiting(c, c.id in planned)
            if waiting is not None:
                out.append({**await base(c), "kind": "plan_watch", "hint": waiting,
                            "target_tab": "timing",
                            **({"main_user": (c.lead_id, c.lead_name or "")}
                               if c.id in backing else {})})
        mine = [c for c in mine if c.status != "approved"
                or (not ChangeService._advance_held(c)
                    and ChangeService._approved_waiting(c, c.id in planned) is None)]
        if not mine:
            return out
        # owed since the change last moved (the last blocker cleared): its
        # newest changelog entry, once for the list
        from app.models.change import ChangeChangelog
        last = dict((await db.execute(
            select(ChangeChangelog.change_id, func.max(ChangeChangelog.performed_at))
            .where(ChangeChangelog.change_id.in_([c.id for c in mine]))
            .group_by(ChangeChangelog.change_id))).all())
        for c in mine:
            nxt = await ChangeService.next_step_missing(db, c)
            if nxt is None or nxt["items"]:
                continue
            out.append({**await base(c), "kind": "advance", "to_status": nxt["to"],
                        "label": ChangeService.ADVANCE_VERBS.get(nxt["to"]),
                        "target_tab": "overview", "since": last.get(c.id),
                        **({"main_user": (c.lead_id, c.lead_name or "")}
                           if c.id in backing else {})})
        return out

    @staticmethod
    async def escalation_targets(db: AsyncSession, changes: list) -> dict:
        """{change id: [user ids]} who a late item on the change escalates
        to (spec §0 one escalation rule): the lead; Project Management's
        members of the change's organization when the lead cannot act or
        there is none (leadless_ids, the rule of the onward hop; A6-03)."""
        idle = await ChangeService.leadless_ids(db, changes)
        out: dict = {}
        pm_ids: Optional[list] = None
        for c in changes:
            if c.id not in idle:
                out[c.id] = [c.lead_id]
                continue
            if pm_ids is None:
                pm_ids = [i for (i,) in (await db.execute(select(Department.id).where(
                    Department.name == "Project Manager",
                    Department.is_active.is_(True)))).all()]
            from app.services.change_people import department_members_of_change_org
            # F7: the project team's PM (backup, else the members)
            from app.services.change_people import team_owner_ids
            out[c.id] = await team_owner_ids(db, c.project_id, pm_ids, real_only=True)
        return out

    @staticmethod
    async def leadless_ids(db: AsyncSession, changes: list) -> set:
        """Ids of the changes whose onward hop has no lead to make it: no
        lead, or a lead who cannot act (inactive, or read-only: no admin and
        no active PLM department, whatever the stored role, _writers).
        Project Management takes those (R18). One query at most."""
        out = {c.id for c in changes if c.lead_id is None
               or (c.lead is not None and not c.lead.is_active)}
        leads = {c.lead_id: c.lead for c in changes
                 if c.id not in out and c.lead is not None
                 and c.lead.role != "admin"}
        if leads:
            can = {u.id for u in await ChangeService._writers(
                db, list(leads.values()))}
            out |= {c.id for c in changes
                    if c.lead_id in leads and c.lead_id not in can}
        return out

    #: The verb of each onward hop, the same as the cockpit's Next step
    #: button (frontend lib/changeStatus.ts TRANSITION_LABELS), so the task
    #: card, "Your actions" and the Next step panel name one step one way.
    ADVANCE_VERBS = {
        "costing": "Close assessment", "quoting": "Close costing",
        "quoted": "Mark offer as sent", "approved": "Record approval",
        "in_implementation": "Start implementation",
        "in_validation": "Finish implementation", "released": "Release change",
        "closed": "Close change",
    }

    @staticmethod
    def _approved_waiting(c, plan_exists: bool = True) -> Optional[str]:
        """Who owes the next step of an approved change, in words, from the
        loaded change (A6-05); None when only the lead's own step is left
        (the release gate, or "Ready: move it on"). F2: without a detailed
        plan the lead's step comes first: nobody can confirm a plan that
        does not exist."""
        from app.services import mother_plants as mp
        if not plan_exists:
            return "Create the detailed plan (Timing tab): then the teams confirm it"
        if c.bank_build_mode is None:
            return "Waiting for Logistics: decide the bank build"
        if mp.is_mother_plant(c):
            if c.timing_validated_at is None:
                return "Waiting for the teams to confirm the plan; then validate the timing"
            return None
        if c.customer_relevant and c.plan_published_at is None:
            return "Publish the plan (Timing tab): the customer is told the dates"
        if c.timing_validated_at is None:
            return "Waiting for the teams to confirm the plan; then validate the timing"
        if any(GATE_TARGET_STATUS.get(g.gate_key) == "in_implementation"
               and g.decision != "yes" for g in c.gates):
            return ChangeService.APPROVED_GATE_HINT
        return None

    APPROVED_GATE_HINT = "Decide the release gate (or override it), then start implementation"

    @staticmethod
    def _advance_held(c) -> bool:
        """What next_step_missing would list anyway, read from the loaded
        change without a query: a department's costing still open, a 'not
        feasible' answer, the internal approval missing, no customer yes yet,
        no bank-build decision. Saves its ~20 queries per change on the
        polled task list (R34)."""
        from app.services import early_costing
        to = ChangeService.next_step_target(c)
        if (to in ("costing", "quoting") and c.status in ("in_assessment", "costing")
                and any(a.verdict == "not_feasible" for a in c.assessments)):
            return True
        if c.status == "costing":
            if early_costing.state(c)["pending"]:
                return True
            if to == "approved" and c.internal_approved_at is None:
                return True
        # the customer has not said yes (hard), the bank build is open (todo)
        if to == "approved" and c.status == "quoted" and c.customer_response != "accepted":
            return True
        if to == "in_implementation" and c.bank_build_mode is None:
            return True
        return False

    @staticmethod
    def _last_costing_finalized(c) -> Optional[datetime]:
        """When the last department finalized its costing (C5), from the
        assessment rows' details; None when none says."""
        out = None
        for a in c.assessments:
            raw = a.details_dict.get("costing_finalized_at")
            try:
                t = datetime.fromisoformat(raw) if raw else None
            except (TypeError, ValueError):
                t = None
            if t is not None and (out is None or t > out):
                out = t
        return out

    @staticmethod
    async def my_actions(
        session: AsyncSession, change: ChangeRequest, user: User,
    ) -> list[dict]:
        """Task 19: the current user's open, actionable items on this one
        change - the cockpit's 'Your actions' panel. Every authz check below
        mirrors the endpoint that actually performs the action; see the
        docstring on each for the mirrored source."""
        from app.models.workflow import WfInstance, WfInstanceTask, WfStep
        from app.services.workflow_service import WorkflowService

        actions: list[dict] = []
        if user.effective_role == "viewer":
            return actions    # read-only: every write is refused (R24)
        dept_ids = set(await WorkflowService.effective_department_ids(session, user))

        # kind "assessment": active change-scoped assessment tasks in the
        # user's departments, or owned by them. Mirrors GET /changes/my-tasks
        # (changes.py my_change_tasks) narrowed to this one change.
        assess_dept_ids = {a.department_id for a in change.assessments}
        dept_names: dict[int, str] = {}
        if assess_dept_ids:
            rows = (await session.execute(
                select(Department.id, Department.name)
                .where(Department.id.in_(assess_dept_ids)))).all()
            dept_names = {i: n for i, n in rows}
        # Spec §16 P1-2: assessment work exists only while the change is in
        # assessment, and only on the first routing stage (plus departments
        # added by deviation). PM/Sales rows of later stages are no
        # assessment, whatever their engine task says.
        from app.services.early_stage_service import EarlyStageService
        from app.services.change_routing_service import ChangeRoutingService
        first_stage = EarlyStageService.first_stage(change)
        # R/A rows owed outside the assessment phase stay owed whatever the
        # change status: a deviation add (step-less task) of a later stage,
        # or a row added after its stage passed (the routing repair never
        # waives them), also once the instance has completed. The
        # department still answers; the lead is flagged below for the late
        # ones. Judged on the row's task, not on the instance being live.
        live = change.status not in ("released", "closed", "rejected", "cancelled")
        task_insts = (await session.execute(
            select(WfInstance).where(
                WfInstance.change_id == change.id,
                WfInstance.status.in_(("active", "completed"))))).scalars().all()
        owed = (ChangeRoutingService.owed_stepless_rows(change, task_insts)
                if live else [])
        late = ChangeRoutingService.late_rows(change, task_insts) if live else []
        # A row no task was ever made for that carries its own "active"
        # (a routing add with no instance to hang a task off) is owed too.
        owed_ids = {a.id for a in owed} | {
            a.id for a in change.assessments
            if live and a.task is None and a.status == "active"
            and a.rasic_letter in BLOCKING_LETTERS} | {
            # A3-06: an answer sent back in costing is owed again
            a.id for a in change.assessments
            if change.status == "costing" and "sent_back" in a.details_dict}
        for a in change.assessments:
            if a.id not in owed_ids and (
                    change.status != "in_assessment"
                    or not EarlyStageService.is_assessment_row(a, first_stage)):
                continue
            if a.effective_status != "active":
                continue
            # Only R/A letters owe a submit — a Consulted/Support row is
            # active with its stage so the department may chime in, but it
            # gates nothing and must not read as owed work (mirrors the
            # my-tasks filter in changes.py my_change_tasks). Exception: a
            # non-blocking row somebody explicitly took (owner) is that
            # person's to-do.
            # R18: a C/S department owning open check items closes them
            # (spec §4), as in my-tasks
            checks = (len([x for x in change.concerns if x.is_check and x.is_open
                           and a.department_id in x.owner_department_ids])
                      if change.status == "in_assessment"
                      and cm_switches.on("ASSESSMENT_V2") else 0)
            if (a.rasic_letter not in BLOCKING_LETTERS
                    and a.effective_owner_id != user.id and not checks):
                continue
            if a.department_id not in dept_ids and a.effective_owner_id != user.id:
                continue
            actions.append({
                "kind": "assessment",
                "label": (f"Close the check items for {dept_names.get(a.department_id, a.department_id)} ({checks})"
                          if checks and a.rasic_letter not in BLOCKING_LETTERS else
                          f"Submit assessment for {dept_names.get(a.department_id, a.department_id)}"),
                "target_tab": "assessments",
                "assessment_id": a.id,
                "department_id": a.department_id,
                "_owned": a.effective_owner_id == user.id,
                # D2b: overdue, the named backup has it too (promote_overdue)
                "_overdue": a.due_date is not None and a.due_date < datetime.utcnow(),
            })

        # kind "late_assessment": the lead's flag for a department added to
        # a stage after it had passed that still owes its answer. Chase it,
        # or take the department off by routing deviation.
        from app.services.change_people import holds_lead
        if late and (holds_lead(change, user)
                     or (user.effective_role == "admin"
                         and getattr(user, "acts_as_department_id", None) is None)):
            late_names = dict((await session.execute(
                select(Department.id, Department.name).where(
                    Department.id.in_({a.department_id for a in late})))).all())
            for a in late:
                actions.append({
                    "kind": "late_assessment",
                    "label": (f"Chase {late_names.get(a.department_id, a.department_id)}: "
                              f"assessment owed on stage {a.stage_order}, added "
                              "after the stage had passed"),
                    "target_tab": "assessments",
                    "assessment_id": a.id,
                    "department_id": a.department_id,
                    # The other way out: take the department off the routing
                    # (op remove, the lead / PM / admin), offered beside Chase.
                    "stage_order": a.stage_order,
                    "department_name": late_names.get(a.department_id),
                })

        # kind "wf_task": active ECN (part-revision-scoped) tasks spawned by
        # this change, in the user's departments or owned by them. Mirrors
        # WorkflowService.get_my_tasks, narrowed to this change via
        # PartRevision.originating_change_id.
        task_rows = (await session.execute(
            select(WfInstanceTask, WfStep.step_name)
            .join(WfInstance, WfInstance.id == WfInstanceTask.instance_id)
            .join(PartRevision, PartRevision.id == WfInstance.part_revision_id)
            .outerjoin(WfStep, WfStep.id == WfInstanceTask.step_id)
            .where(
                PartRevision.originating_change_id == change.id,
                WfInstance.status == "active",
                WfInstanceTask.status == "active",
                WfInstanceTask.is_actionable == True,  # noqa: E712
            ))).all()
        for t, step_name in task_rows:
            if t.department_id not in dept_ids and t.owner_id != user.id:
                continue
            actions.append({
                "kind": "wf_task",
                "label": f"Complete {step_name or 'workflow'} task",
                # The ECN check flows run through implementation (Timing tab)
                # and finish during validation (Release tab).
                "target_tab": ("release"
                               if change.status in ("in_validation", "released")
                               else "timing"),
                "task_id": t.id,
                "role_department_id": t.department_id,
                "_owned": t.owner_id == user.id,
            })

        # kind "deviation_decision": pending transition deviations this user
        # may decide. Mirrors ChangeService.decide_transition_deviation's
        # authz exactly (4-eyes rule + engineer/admin + lead-or-admin).
        for dev in change.transition_deviations:
            if dev.status != "pending":
                continue
            if await ChangeService.deviation_decide_refusal(session, change, dev, user):
                continue
            actions.append({
                "kind": "deviation_decision",
                "label": ChangeService.deviation_label(dev),
                "target_tab": "overview",
                "deviation_id": dev.id,
                # what the decide panel shows without another request
                "to_status": dev.to_status,
                "reason": dev.reason,
            })

        # kind "routing_deviation_decision": somebody added a department to
        # the assessment (or otherwise changed the routing) and the decision
        # is this user's. Mirrors ChangeRoutingService.user_can_decide_deviation.
        if change.status in ("in_assessment", "costing"):
            from app.models.change import ChangeRouting
            from app.services.change_routing_service import (
                ChangeRoutingService, _pending_proposers)
            from app.services.change_people import is_acting
            routing = (await session.execute(
                select(ChangeRouting).where(ChangeRouting.change_id == change.id)
            )).scalar_one_or_none()
            if (routing is not None
                    and routing.deviation_status == "pending_approval"
                    and ChangeRoutingService.user_can_decide_deviation(
                        change, routing, user.id,
                        acting=is_acting(user),
                        proposers=await _pending_proposers(session, routing),
                        lead_idle=bool(await ChangeService.leadless_ids(
                            session, [change])) and change.lead_id is not None,
                        pm_ok=await ChangeRoutingService.deviation_pm_ok(
                            session, user))):
                actions.append({
                    "kind": "routing_deviation_decision",
                    "label": "Decide added department",
                    "target_tab": "assessments",
                })

        # kind "impact_confirm": picking and locking the impacted set is the
        # first step INSIDE scoping — capture is Project Management writing the request
        # down, the impacted set is Development's call (the lead and PM may
        # pick too; Development confirms). So it is offered
        # in 'scoping' only, and offered even when the set is still empty
        # (that is the work). Locking unblocks assessment (the -> in_assessment
        # hard gate in transition()). Mirrors
        # ChangeService.user_can_confirm_impact / POST
        # /changes/{id}/impact/confirm's authz (changes.py confirm_impact).
        if (change.status == "scoping" and change.impact_confirmed_at is None
                and change.impact_confirm_step
                and await ChangeService.user_can_confirm_impact(session, user)):
            actions.append({
                "kind": "impact_confirm",
                # Development picks the set itself (it no longer waits on
                # PM to pick first) and then confirms it.
                "label": "Pick and confirm impacted items",
                "target_tab": "impacted",
            })

        # kind "needs_info": the scoping meeting could not decide because
        # something is missing. The question its decision raised is the
        # decider's department's (2026-10-14); whoever may answer it (that
        # department, Sales, Project Management) gets the action. Cleared by
        # recording a follow-up meeting that reaches a real decision.
        latest = ChangeService.pending_info_request(change)
        if latest is not None:
            from app.services.meeting_service import MeetingService
            flag = next((c for c in change.concerns
                         if c.is_open and c.kind == "needs_info"
                         and c.raised_by_meeting_id == latest.id), None)
            may = (await MeetingService.can_answer_question(
                       session, change, flag, user) if flag is not None
                   else await ChangeService._user_in_department(
                       session, user, "Sales"))
            if may:
                actions.append({
                    "kind": "needs_info",
                    "label": "Obtain missing information: "
                             + (latest.decision_reason or "see meeting note"),
                    "target_tab": "scoping",
                })

        actions += await ChangeService._costing_to_close_actions(
            session, change, user, dept_ids)

        # Mother-plant side track (spec §14): send the information, read and
        # understood, inform the mother plant of the validated timing.
        from app.services.mother_plant_service import MotherPlantService
        actions += await MotherPlantService.my_actions(
            session, change, user, dept_ids)

        # Engineering review (spec §17): answer for your department, escalate.
        from app.services.engineering_review_service import EngineeringReviewService
        actions += await EngineeringReviewService.my_actions(
            session, change, user, dept_ids)

        # Validation issues (spec §12): contain / root cause / fix actions
        # for the owner department, the route for PM/lead, the customer
        # decision and "quote the fix" for Sales, and every unacknowledged
        # escalation the user was notified of. Rights mirror the issue
        # endpoints (validation_issues.py).
        from app.services.validation_issue_service import ValidationIssueService
        actions += await ValidationIssueService.my_actions(session, change, user)

        # kind "gate": a gate that guards the currently-reachable transition,
        # not yet decided 'yes', decidable by this user. Mirrors put_gate's
        # authz exactly (changes.py put_gate: admin or the change lead, the
        # lead right stepping aside while acting as a department).
        from app.services.change_people import holds_lead
        if user.effective_role == "admin" or holds_lead(change, user):
            reachable = ALLOWED_TRANSITIONS.get(change.status, set())
            for gate in change.gates:
                target = GATE_TARGET_STATUS.get(gate.gate_key)
                if target in reachable and gate.decision != "yes":
                    actions.append({
                        "kind": "gate",
                        "label": f"Decide gate '{gate.gate_key}'",
                        "target_tab": "d1",
                        "gate_key": gate.gate_key,
                    })

        # The stage-responsibility rows of the task list, from the SAME
        # builder GET /changes/my-tasks uses (stage_tasks): "Hand over to
        # scoping", "Wrap up scoping", the customer response, bank build,
        # costing input ... Every task-list row of this change is an action
        # here; a kind the cockpit already lists under its own name
        # (create_quote = offer_build) is not listed twice.
        if change.status not in ("released", "closed", "cancelled"):
            from app.services import cm_labels
            have = {ChangeService._action_key(a) for a in actions}
            stage_rows = await ChangeService.stage_tasks(session, user, [change], dept_ids)
            # the due rules of My Tasks, so an overdue row reaches the named
            # backup here too (D2b, promote_overdue below)
            from app.services import due_rules
            dated = [dict(r) for r in stage_rows]   # the cockpit keeps its own fields
            await due_rules.annotate_tasks(session, dated, [change])
            for r, d in zip(stage_rows, dated):
                r["overdue"] = bool(d.get("overdue"))
                if r["kind"] == "plan_watch" and d.get("due_date") is not None:
                    r["_due"] = d["due_date"]
            for r in stage_rows:
                key = ChangeService._action_key(r)
                if key in have:
                    continue
                have.add(key)
                kind = r["kind"]
                item = {k: v for k, v in r.items()
                        if k not in ("change_id", "change_number", "title",
                                     "project_id", "project_number",
                                     "project_name", "mine", "hint", "overdue",
                                     "due_date", "since")}
                # the row's own stage-aware label first (R37: one word for
                # one step in My Tasks and here)
                item["label"] = (r.get("label") or r.get("kind_label")
                                 or (cm_labels.TASK_KIND[kind][0]
                                     if kind in cm_labels.TASK_KIND
                                     else cm_labels.label("task_kind", kind)))
                if r.get("hint") and r.get("hint") != item["label"]:
                    item["hint"] = r["hint"]
                item["target_tab"] = (r.get("target_tab")
                                      or STAGE_TASK_TAB.get(kind, "overview"))
                item["_owned"] = bool(r.get("mine"))
                item["_overdue"] = bool(r.get("overdue"))
                item.pop("_due", None)
                if r.get("_due") is not None:
                    item["due_date"] = r["_due"].isoformat()
                actions.append(item)

        if change.status == "approved":
            actions = await ChangeService._one_approved_step(session, change, actions)
        if change.status == "released":
            # the row My Tasks gives the lead after release ("Ready: move it
            # on" -> Close change) is an action here too: the same builder
            async def _ident(c):
                return {"change_id": c.id}
            for r in await ChangeService.advance_tasks(session, user, [change], _ident):
                item = {k: v for k, v in r.items() if k not in ("change_id", "since", "main_user")}
                item["_owned"] = True
                actions.append(item)

        # Project team (spec §18): each item carries the viewer's role on it.
        # "main" items are theirs; "backup" items (the project has another
        # responsible for the owing department) show in a muted "As backup"
        # group. Lead-held and personal items (gates, deviations, escalations
        # the user was notified of, a task they took) are always main.
        from app.services.project_team_service import TeamRoles
        from app.services.change_people import holds_lead
        team = TeamRoles(session, user.id)
        lead = holds_lead(change, user)
        owner = ((change.sales_owner_id, change.sales_owner_name or "")
                 if change.sales_owner_id is not None else None)
        for a in actions:
            owned = bool(a.pop("_owned", False)) or lead
            await team.annotate(a, change.project_id, owned=owned,
                                sales_owner=owner)
            # D2b: an overdue item goes to the named backup too
            await team.promote_overdue(a, change.project_id)
            a.pop("role_department_id", None)
        return actions

    @staticmethod
    async def _one_approved_step(session: AsyncSession, change: ChangeRequest,
                                 actions: list[dict]) -> list[dict]:
        """T9 (test 2026-10-27): an approved change shows ONE next step, in
        the order _approved_waiting walks (plan, bank build, publish,
        the teams' confirmation and timing, then the release gate). The
        release gate is not offered while an earlier step is owed (it was
        listed beside the plan and the bank build); "validate the timing"
        and "decide the release gate" replace the lead's plan_watch row
        (the same step twice). The step that stays carries the plan_watch's
        due."""
        from app.models.change_plan import ChangePlanTask
        planned = (await session.execute(
            select(ChangePlanTask.id).where(
                ChangePlanTask.change_id == change.id,
                ChangePlanTask.plan == "detailed").limit(1))).scalar_one_or_none() is not None
        waiting = ChangeService._approved_waiting(change, planned)
        gate_is_next = waiting == ChangeService.APPROVED_GATE_HINT

        def release_gate(a: dict) -> bool:
            return (a["kind"] == "gate"
                    and GATE_TARGET_STATUS.get(a.get("gate_key")) == "in_implementation")

        if waiting is not None and not gate_is_next:
            actions = [a for a in actions if not release_gate(a)]
        watch = next((a for a in actions if a["kind"] == "plan_watch"), None)
        concrete = next((a for a in actions if a["kind"] == "timing_validate"
                         or release_gate(a)), None)
        if watch is not None and concrete is not None:
            if watch.get("due_date") and not concrete.get("due_date"):
                concrete["due_date"] = watch["due_date"]
            concrete.setdefault("_owned", watch.get("_owned", False))
            actions = [a for a in actions if a is not watch]
        return actions

    @staticmethod
    async def _costing_to_close_actions(
        session: AsyncSession, change: ChangeRequest, user: User,
        dept_ids: set,
    ) -> list[dict]:
        """Spec §8 kinds: the offer, the detailed plan, deviations and the
        release step. Each mirrors the rights of the endpoint that does the
        work (plan_offer.py)."""
        from app.services.change_plan_service import ChangePlanService
        from app.services.offer_service import OfferService
        from app.services.release_service import ReleaseService
        from app.services import release_checklist
        out: list[dict] = []
        in_sales = await ChangeService._user_in_department(session, user, "Sales")

        if change.status == "quoting" and in_sales:
            out.append({"kind": "offer_build",
                        "label": "Build and send the offer",
                        "target_tab": "offer"})
        if change.status == "quoted" and in_sales:
            offer = await OfferService.expiring_offer(session, change)
            if offer is not None:
                left = OfferService.days_left(offer)
                out.append({
                    "kind": "offer_expiring",
                    "label": (f"Offer v{offer.version} expired"
                              if left < 0 else
                              f"Offer v{offer.version} expires in {left} day(s)"),
                    "target_tab": "offer", "offer_id": offer.id,
                    "days_left": left,
                })

        if change.status == "approved" and change.timing_validated_at is None:
            if await ChangePlanService.tasks(session, change, "detailed"):
                state = await ChangePlanService.feedback_state(session, change, user)
                for row in state["required"]:
                    from app.services.change_people import coordinates as _coord
                    if row["department_id"] not in dept_ids and not (
                            row.get("no_member") and await _coord(session, change, user)):
                        continue
                    if row["verdict"] == "confirmed" and not row["stale"]:
                        continue
                    out.append({
                        "kind": "plan_feedback",
                        "label": f"Confirm the detailed plan for "
                                 f"{row['department_name']}",
                        "target_tab": "timing",
                        "department_id": row["department_id"],
                    })
                if (state["all_confirmed"]
                        and await ChangePlanService.may_validate_timing(
                            session, change, user)):
                    out.append({"kind": "timing_validate",
                                "label": "Every team confirmed: validate the timing",
                                "target_tab": "timing"})

        if change.status in ("approved", "in_implementation", "in_validation"):
            n = await ChangePlanService.open_deviation_count(session, change)
            if n and await ChangePlanService.may_decide_deviation(session, change, user):
                out.append({"kind": "plan_deviation",
                            "label": f"Decide {n} move(s) with plan "
                                     "deviations: lock or escalate to the "
                                     "customer",
                            "target_tab": "timing", "count": n})

        if change.status == "in_validation":
            answered = {r.check_key: r for r in await ReleaseService.rows(session, change)}
            names = {i: n for i, n in (await session.execute(
                select(Department.id, Department.name))).all()}
            by_name = {n: i for i, n in names.items()}
            open_by_dept: dict[int, int] = defaultdict(int)
            # C7: a department with no real member here is answered by the
            # lead or PM, so it is their action (not an admin's to-do)
            unstaffed: set = set()
            if (user.effective_role != "admin"
                    and await ReleaseService.is_pm_or_lead(session, change, user)):
                unstaffed = await ReleaseService.unstaffed_department_ids(
                    session, change, await ReleaseService.view_rows(session, change))
            # N1: only the rows the Release tab shows for this change
            for key in release_checklist.keys_for(change, answered):
                row = answered.get(key)
                if row is not None and row.status in ("done", "na"):
                    continue
                did = (row.department_id if row is not None
                       else by_name.get(release_checklist.owner_for(key)))
                if did is not None and (did in dept_ids or did in unstaffed):
                    open_by_dept[did] += 1
            for did, n in sorted(open_by_dept.items()):
                fallback = did in unstaffed and did not in dept_ids
                out.append({"kind": "release_check",
                            "label": (f"Answer {n} release check(s) for "
                                      f"{names.get(did, did)}"
                                      + (" (no member here: you answer)"
                                         if fallback else "")),
                            "target_tab": "release", "department_id": did,
                            "count": n})
            if (change.lessons_done_at is None
                    and await ReleaseService.is_pm_or_lead(session, change, user)):
                out.append({"kind": "lessons_step",
                            "label": "Record lessons learned and complete the step",
                            "target_tab": "release"})
        return out

    @staticmethod
    async def has_rejection_letter(
        session: AsyncSession, change: ChangeRequest,
    ) -> bool:
        """Is the explanation sent to the customer on file? Shared by the close
        gate and the my-tasks hint, so the badge and the block agree."""
        return bool((await session.execute(
            select(func.count()).select_from(ChangeAttachment).where(
                ChangeAttachment.change_id == change.id,
                ChangeAttachment.kind == "rejection_letter"))).scalar() or 0)

    @staticmethod
    async def has_info_response(
        session: AsyncSession, change: ChangeRequest,
        concern_id: Optional[int] = None,
    ) -> bool:
        """Did the answer to a needs-info question arrive as a document?

        Counts documents filed INTO that concern's container — the answer to
        THIS question, not to some earlier one. Change-level info_response
        files still count, for exchanges recorded before containers existed."""
        q = select(func.count()).select_from(ChangeAttachment).where(
            ChangeAttachment.change_id == change.id)
        if concern_id is not None:
            q = q.where(
                (ChangeAttachment.concern_id == concern_id)
                | ((ChangeAttachment.concern_id.is_(None))
                   & (ChangeAttachment.kind == "info_response")))
        else:
            q = q.where(ChangeAttachment.kind == "info_response")
        return bool((await session.execute(q)).scalar() or 0)

    @staticmethod
    def unanswered_questions(change: ChangeRequest) -> list:
        """Every open, unanswered QUESTION on the change, newest last.

        Sales is the customer contact relationship, so Sales answers whatever the
        team needs asked — a tolerance question from APQP is as much a customer
        question as one the scoping meeting raised. Attribution says who wants
        to know, not who has to go and ask, so department-raised and Team flags
        count alike. reject_proposal is excluded: an objection is not a
        question, and nobody can answer it on the objector's behalf.
        """
        if change.status in TERMINAL_STATUSES:
            return []
        # C33: a check item is not asked of anybody: the owning department
        # checks it in its assessment.
        return sorted(
            (c for c in change.concerns
             if c.is_open and c.is_question and c.answered_at is None),
            key=lambda c: c.id)

    @staticmethod
    def answered_questions(change: ChangeRequest) -> list:
        """Open questions that HAVE an answer waiting on a verdict, newest last.

        The mirror of unanswered_questions: Sales has done its part, and the
        errand now belongs to whoever asked — is this answer good enough to
        settle the point? An answered question left open forever is the same
        stall as an unanswered one, so it gets its own task rather than
        quietly leaving the list."""
        if change.status in TERMINAL_STATUSES:
            return []
        return sorted(
            (c for c in change.concerns
             if c.is_open and c.is_question and c.answered_at is not None),
            key=lambda c: c.answered_at)

    @staticmethod
    def open_team_question(change: ChangeRequest):
        """The open Team needs_info flag, or None — the question Sales owes an
        answer to. Distinct from pending_info_request (which reads the meeting
        decision): this one disappears the moment Sales marks it solved, which
        is what the task list keys off."""
        return next((c for c in change.concerns
                     if c.is_open and c.is_question
                     and c.department_id is None), None)

    @staticmethod
    async def confirm_rejection_sent(
        session: AsyncSession, change: ChangeRequest, user_id: int,
    ) -> ChangeRequest:
        """Record that the rejection reached the customer, then close the
        change in the same breath — the send IS the last open step, so leaving
        the change sitting in 'rejected' afterwards would just be a second
        button for the same fact. Closing runs through transition() so the
        changelog chain and the gates stay exactly as they are everywhere else.
        """
        if change.status != "rejected":
            raise ChangeError("Only a rejected change has a rejection to send")
        if change.rejection_sent_at is not None:
            raise ChangeError("Rejection was already confirmed as sent")
        if not await ChangeService.has_rejection_letter(session, change):
            raise ChangeError(
                "No rejection letter on file: attach the explanation sent to "
                "the customer first")
        change.rejection_sent_at = datetime.utcnow()
        change.rejection_sent_by = user_id
        await session.flush()
        await ChangeService.append_changelog(
            session, change, "rejection_sent",
            "Rejection sent to the customer", user_id,
            field_name="rejection_sent_at",
            new_value=str(change.rejection_sent_at))
        await ChangeService.transition(session, change, "closed", user_id)
        return change

    # Each routed department assesses the objects in ITS domain. The impacted
    # set names articles; the tools that produce them, the equipment that
    # assembles them and the gauges that check them are already recorded as
    # part relations, so the buckets derive themselves instead of asking
    # someone to re-list what the data already knows.
    #
    # Category -> the object "type" a caller sees. Deliberately renamed:
    # assembly_equipment is "equipment" in every conversation about it.
    _OBJECT_TYPE_BY_CATEGORY = {
        "tool": "tool",
        "assembly_equipment": "equipment",
        "eoat": "equipment",
        "gauge": "gauge",
        "article": "part",
    }
    # Department -> the categories it owns. A department outside this map still
    # assesses (it just has no objects of its own), and there is no controlled-
    # document entity in the model yet, so APQP gets gauges only.
    _DOMAIN_BY_DEPARTMENT = {
        "Tool Engineer": ("tool",),
        "Manufacturing Engineer": ("assembly_equipment", "eoat"),
        "APQP": ("gauge",),
        "Development": ("article",),
    }

    @staticmethod
    async def assessment_evidence_state(
        session: AsyncSession, change: ChangeRequest,
    ) -> dict:
        """Per assessment: does it have evidence, does it have the customer
        deck, does it have an RFQ, and does its checklist say an RFQ is
        expected? Cheap enough to answer for the whole change in one query, so
        the UI can nudge without asking per row.
        """
        blank = {"has_evidence": False, "has_change_ppt": False, "has_rfq": False}
        rows = (await session.execute(
            select(ChangeAttachment.assessment_id, ChangeAttachment.kind)
            .where(ChangeAttachment.change_id == change.id,
                   ChangeAttachment.assessment_id.is_not(None)))).all()
        out: dict[int, dict] = {}
        for assessment_id, kind in rows:
            state = out.setdefault(assessment_id, dict(blank))
            state["has_evidence"] = True
            if kind == "rfq":
                state["has_rfq"] = True
            if kind == "change_ppt":
                state["has_change_ppt"] = True
        for a in change.assessments:
            state = out.setdefault(a.id, dict(blank))
            keys = {i.get("key") for i in (a.details_dict.get("impacts") or [])
                    if isinstance(i, dict) and i.get("impacted")}
            state["rfq_expected"] = bool(keys & checklist.RFQ_EXPECTED_KEYS)
        for state in out.values():
            state.setdefault("rfq_expected", False)
        return out

    @staticmethod
    async def _may_attach_evidence(
        session: AsyncSession, change: ChangeRequest,
        assessment: ChangeAssessment, actor: User,
    ) -> bool:
        """The assessed department, or whoever is accountable for the change as
        a whole. Same shape as the lead-time rule — evidence and the number it
        supports are the same conversation."""
        from app.services.workflow_service import WorkflowService
        from app.services.meeting_service import MeetingService
        from app.services.change_people import holds_lead
        if (actor.effective_role == "admin" or holds_lead(change, actor)
                or await MeetingService.user_is_pm_member(session, actor)
                or await ChangeService._user_in_department(session, actor, "Sales")):
            return True
        return await WorkflowService.actor_in_department(
            session, actor, assessment.department_id)

    @staticmethod
    async def set_cost_lead_time(
        session: AsyncSession, change: ChangeRequest, department_id: int,
        lead_time_days: int, actor: User,
    ) -> ChangeAssessment:
        """Record how many CALENDAR days THIS department's work adds to the
        timeline (costing positions carry an explicit unit; this number never
        did, and the summation reads both in calendar days).

        It lives on the department's own assessment row rather than a new
        table: it is that department's answer, changes when they resubmit, and
        the summation already reads the row. Writable by a member of that
        department (their own number) or by the people accountable for the
        change as a whole — PM, Sales, the lead, an admin — who routinely fill
        it in on someone's behalf during the costing meeting.
        """
        if lead_time_days < 0:
            raise ChangeError("Lead time cannot be negative")
        rows = (await session.execute(
            select(ChangeAssessment).where(
                ChangeAssessment.change_id == change.id,
                ChangeAssessment.department_id == department_id)
            .order_by(ChangeAssessment.stage_order))).scalars().all()
        if not rows:
            raise ChangeError(
                f"Department {department_id} has no assessment on this change")
        from app.services.workflow_service import WorkflowService
        from app.services.meeting_service import MeetingService
        from app.services.change_people import holds_lead
        privileged = (
            actor.effective_role == "admin"
            or holds_lead(change, actor)
            or await MeetingService.user_is_pm_member(session, actor)
            or await ChangeService._user_in_department(session, actor, "Sales"))
        if not privileged and not await WorkflowService.actor_in_department(
                session, actor, department_id):
            raise ChangeError(
                "Only a member of that department, the change lead, Project "
                "Management, Sales or an admin may set its lead time")
        from app.services import early_costing
        if not privileged and early_costing.is_finalized(change, department_id):
            raise ChangeError(
                "The department's costing is finalized: reopen it to change "
                "the lead time")
        a = rows[0]
        old_value = a.lead_time_impact_days
        a.lead_time_impact_days = lead_time_days
        await session.flush()
        await ChangeService.append_changelog(
            session, change, "cost_lead_time_set",
            f"Lead time for dept {department_id}: {lead_time_days} day(s)",
            actor.id, field_name="lead_time_impact_days",
            old_value=old_value, new_value=lead_time_days)
        return a

    @staticmethod
    async def open_tool_changes(session: AsyncSession, change: ChangeRequest) -> list[str]:
        """C21 (spec §8-9 SOFT "tool change done per tool"): the part numbers
        whose check workflow still has its "Implement tool change" step
        open: its R/A task not approved, or not reached yet (tasks are
        created stage by stage, so an active instance before the step's
        stage has no task row). One query."""
        from sqlalchemy import and_, or_
        from app.models.workflow import WfInstance, WfInstanceTask, WfStage, WfStep
        from app.services.wf_seed_service import TOOL_CHANGE_STEP
        rev_ids = [i.resulting_revision_id for i in change.impacted_items
                   if i.resulting_revision_id is not None]
        if not rev_ids:
            return []
        from app.models.part import PartRevision
        rows = (await session.execute(
            select(Part.part_number)
            .select_from(WfInstance)
            .join(WfStage, WfStage.template_id == WfInstance.template_id)
            .join(WfStep, WfStep.stage_id == WfStage.id)
            .join(PartRevision, PartRevision.id == WfInstance.part_revision_id)
            .join(Part, Part.id == PartRevision.part_id)
            .outerjoin(WfInstanceTask, and_(
                WfInstanceTask.instance_id == WfInstance.id,
                WfInstanceTask.step_id == WfStep.id,
                WfInstanceTask.is_actionable.is_(True),
                # F16: the Tool Engineer's R is the tool change; Project
                # Management's A on the step does not hold the tool
                WfInstanceTask.rasic_letter == "R",
                # T18: a step waived as not applicable is no open tool change
                WfInstanceTask.status.not_in(("approved", "noted", "waived"))))
            .where(WfInstance.part_revision_id.in_(rev_ids),
                   WfInstance.status.in_(("active", "completed")),
                   WfStep.step_name == TOOL_CHANGE_STEP,
                   or_(WfInstanceTask.id.is_not(None),
                       and_(WfInstance.status == "active",
                            WfInstance.current_stage_order < WfStage.stage_order))))
        ).scalars().all()
        return sorted(set(rows))

    @staticmethod
    async def _settle_estimate_checks(session: AsyncSession,
                                      change: ChangeRequest) -> None:
        """The open price an 'above' quote caused is settled (Absorb, or
        the customer accepted the offer pricing it): those positions read
        'settled', so a later price_open for another cause (a scope change
        after approval, start at risk) does not bring back their old
        'Estimate low' task."""
        from sqlalchemy import update as _update
        from app.models.change_cost import CostingPosition
        await session.execute(
            _update(CostingPosition)
            .where(CostingPosition.change_id == change.id,
                   CostingPosition.estimate_check == "above")
            .values(estimate_check="settled")
            .execution_options(synchronize_session="fetch"))

    @staticmethod
    def owes_costing_input(assessment: ChangeAssessment) -> bool:
        """Does this department still owe a number at costing?

        A department that answered its checklist and ticked NOTHING has already
        given its answer — Packaging saying "no change for us" is not silence,
        and asking it again for a cost is asking it to repeat itself. It keeps
        the task only if it nevertheless declared money or time.

        An assessment with no checklist at all is a different animal: nothing
        was concluded, so it still owes. Legacy rows written before the
        checklist existed land here and keep their task, which is the safe
        side of the line.
        """
        # "Not impacted" is a complete answer (Packaging's questionnaire):
        # costing does not wait on it (spec §16).
        if assessment.details_dict.get("impacted") is False:
            return bool(assessment.cost_impact or assessment.lifecycle_cost
                        or assessment.lead_time_impact_days)
        impacts = assessment.details_dict.get("impacts")
        if not isinstance(impacts, list):
            return True
        if any(i.get("impacted") for i in impacts if isinstance(i, dict)):
            return True
        return bool(assessment.cost_impact or assessment.lifecycle_cost
                    or assessment.lead_time_impact_days)

    @staticmethod
    async def costing_pending_department_ids(
        session: AsyncSession, change: ChangeRequest,
    ) -> list[int]:
        """Departments that owe a cost input and have not finalized it yet:
        the costing pipeline's open work (2026-10-14, per department).

        A department owes once it said the change is feasible and its
        checklist marked something impacted (owes_costing_input); it may
        finalize right after its own assessment submit, while the change is
        still in assessment, so the list runs in assessment AND in costing.
        Before that nobody owes a number, and afterwards the totals are
        already snapshotted. Finalizing needs a line or a position (a zero
        line is an answer, nothing is silence: early_costing.finalize)."""
        if change.status not in ("in_assessment", "costing"):
            return []
        from app.services import early_costing
        return early_costing.state(change)["pending"]

    @staticmethod
    async def _validate_impacts(
        session: AsyncSession, department_id: int, details: dict,
        stored: Optional[dict] = None,
    ) -> None:
        """The D-tab checklist: "does the change impact X?" per catalog item.

        Validated where it is written, because costing prices these rows later
        and a stray activity_id would price another department's work. Free
        text is allowed with a label only — the catalog is a starting list,
        not a cage.

        Every checklist row must be answered yes or no: an unticked box used
        to mean either "checked, not impacted" or "never looked at". The
        answer is the truth; `impacted` is derived from it so costing keeps
        reading what it always read."""
        impacts = details.get("impacts")
        dept = await session.get(Department, department_id)
        dept_name = dept.name if dept is not None else None
        # R1/R4 (click-through R38): the checklist is the answer, not the
        # verdict alone. Under ASSESSMENT_V2 a submit without it is judged as
        # an empty checklist; "not impacted" stands in for it only where the
        # department has its own questionnaire (Packaging).
        not_impacted = details.get("impacted") is False and (
            not cm_switches.on("ASSESSMENT_V2")
            or checklist.has_questionnaire(dept_name))
        if impacts is None:
            if not cm_switches.on("ASSESSMENT_V2") or not_impacted:
                return
            impacts = []
        if not isinstance(impacts, list):
            raise ChangeError("details.impacts must be a list")
        # Current items plus the legacy ones: an answer stored before the
        # checklist changed resubmits as it is (only current items are owed).
        allowed_keys = checklist.accepted_keys_for(dept_name)
        answered: set[str] = set()
        catalog = None
        for entry in impacts:
            if not isinstance(entry, dict):
                raise ChangeError("Each impacts entry must be an object")
            answer = entry.get("answer")
            if answer is not None and answer not in ("yes", "no"):
                raise ChangeError(f"Invalid checklist answer '{answer}': yes or no")
            if answer is not None:
                entry["impacted"] = answer == "yes"
            key = entry.get("key")
            if key is not None:
                if key not in allowed_keys:
                    raise ChangeError(
                        f"'{key}' is not a checklist item for this department")
                choice = entry.get("choice")
                if choice is not None:
                    valid = checklist.choices_for(key, dept_name)
                    if choice not in valid:
                        raise ChangeError(
                            f"'{choice}' is not a valid choice for '{key}'")
                if answer is not None:
                    answered.add(key)
                continue
            # Read-tolerant: rows stored before the checklist became a fixed
            # set still carry an activity id or a bare label. They are accepted
            # as they are rather than rewritten, so an old assessment can be
            # resubmitted without losing what it said.
            activity_id = entry.get("activity_id")
            if activity_id is None:
                if not (entry.get("label") or "").strip():
                    raise ChangeError(
                        "A checklist item needs a key (or a legacy label)")
                continue
            if catalog is None:
                catalog = {a for (a,) in await session.execute(
                    select(AssessmentActivity.id).where(
                        AssessmentActivity.department_id == department_id))}
            if activity_id not in catalog:
                raise ChangeError(
                    f"Activity {activity_id} is not in this department's catalog")

        # No is an answer, silence is not. Exempt: the department's own
        # questionnaire said "not impacted" (the form hides the checklist
        # then), and old submissions made only of legacy rows — an activity
        # id, or a bare line with no answer. A new free line carries an
        # answer, so it cannot stand in for the keyed rows.
        legacy_only = bool(impacts) and all(
            e.get("activity_id") is not None
            or (e.get("key") is None and e.get("answer") is None)
            for e in impacts)
        if not not_impacted and not legacy_only:
            missing = [i["label_en"] for i in checklist.items_for(dept_name)
                       if i["key"] not in answered]
            # An assessment started on the earlier checklist (the 13 common
            # items) is judged against the set it was started with: a draft
            # or resubmit carrying a key only that set had is complete when
            # that set is answered. Derived from the keys, no stored version:
            # the new checklist never asks a legacy-only key, so its answers
            # can never carry one. Only what is ALREADY on the row counts
            # (its stored answer or kept draft): a legacy key in the
            # incoming payload alone must not let a new assessment skip the
            # current checklist.
            if missing and ChangeService._started_on_legacy_checklist(
                    dept_name, stored):
                missing = [i["label_en"]
                           for i in ChangeService._legacy_checklist(dept_name)
                           if i["key"] not in answered]
            if missing:
                raise ChangeError(
                    "Checklist incomplete, unanswered: " + ", ".join(missing))
            # In flight: an answer started on the earlier checklist resubmits
            # as it is (the verdict evidence came with the new checklist).
            if cm_switches.on("ASSESSMENT_V2") and not \
                    ChangeService._started_on_legacy_checklist(dept_name, stored):
                ChangeService._validate_verdict_evidence(dept_name, impacts)

    @staticmethod
    def _validate_verdict_evidence(dept_name: Optional[str], impacts: list) -> None:
        """Spec §4 verdict (ASSESSMENT_V2): impact yes -> each Yes says what
        changes (part, tool, process sheet) and its evidence (the row's
        remark); impact no -> each No of the department's checklist carries
        its reference (checklist, drawing, report: `ref`). Junk ("ok",
        "checked") is refused like any evidence."""
        from app.services.cm_rules import says_what

        def name(e: dict) -> str:
            return (checklist.label_for(e["key"], dept_name) or e["key"]
                    if e.get("key") else (e.get("label") or "a free line"))

        answered = [e for e in impacts
                    if isinstance(e, dict) and e.get("answer") in ("yes", "no")]
        yes = [e for e in answered if e["answer"] == "yes"]
        if yes:
            # a free line's own label says what; its remark may add the rest.
            # R4: words alone ("tool change needed") are no evidence: a Yes
            # names a drawing or document number, or a value with its unit;
            # on a row that owes filed documents (external modification),
            # those files are the evidence and the submit holds for them.
            def evidenced(e: dict) -> bool:
                text = ((e.get("remark") or "") if e.get("key")
                        else f"{e.get('label') or ''} {e.get('remark') or ''}")
                return says_what(text) and (
                    not cm_switches.YES_NEEDS_NUMBER
                    or any(c.isdigit() for c in text)
                    or bool(e.get("key") and checklist.required_documents(e["key"])))
            thin = [name(e) for e in yes if not evidenced(e)]
            if thin:
                raise ChangeError(
                    "Impact yes: say for each Yes in a few words what changes "
                    "(part, tool, process sheet, document)"
                    + (" and the evidence (a drawing or document number, or a "
                       "value with its unit)" if cm_switches.YES_NEEDS_NUMBER else "")
                    + ": " + ", ".join(thin))
            return
        # the rows the current checklist asks (a legacy key rides along as
        # it was stored)
        current = checklist.keys_for(dept_name)
        shown = {e["key"] for e in answered
                 if e.get("key") in current and says_what(e.get("ref"))}
        bare = list(dict.fromkeys(
            name(e) for e in answered
            if e.get("key") in current and e["key"] not in shown))
        if bare and cm_switches.NO_NEEDS_REFERENCE:
            raise ChangeError(
                "Impact no: give each No its reference (the checklist, drawing "
                "or report that shows it, e.g. 'DRW-4471 rev C'): " + ", ".join(bare))

    # The department extras the checklist carried before 2026-09-25 (on top
    # of the 13 common LEGACY_ITEMS); their keys live on in the new lists.
    _LEGACY_DEPARTMENT_KEYS = {
        "APQP": ("pfmea_update", "control_plan_update"),
        "Development": ("article_design_update",),
        "Packaging Engineer": ("layout_change", "packaging_type_change",
                               "packaging_modification"),
    }

    @staticmethod
    def _legacy_checklist(dept_name: Optional[str]) -> list[dict]:
        """The checklist as it was served before 2026-09-25: the 13 common
        items, then the department's extras of that time."""
        items = [{"key": i[0], "label_en": i[2]} for i in checklist.LEGACY_ITEMS]
        for key in ChangeService._LEGACY_DEPARTMENT_KEYS.get(dept_name or "", ()):
            items.append({"key": key,
                          "label_en": checklist.label_for(key, dept_name) or key})
        return items

    @staticmethod
    def _hold_line(change: ChangeRequest, c) -> str:
        """One item holding a department's submit (R37 words): what it is,
        its state and who owes the next move."""
        if c.is_check:
            return f"#{c.id} check item '{c.note}': close it with what you found"
        if c.kind != "needs_info":
            return f"#{c.id} cancel vote '{c.note}': its raiser or PM withdraws it"
        if c.answered_at is not None:
            return f"#{c.id} question '{c.note}': answered, settle it (Close question)"
        if cm_switches.ASKER_OWNS_QUESTION and change.status not in ("captured", "scoping"):
            return f"#{c.id} question '{c.note}': get the answer, record it and close it"
        who = ("Sales" if c.answer_from in ("customer", "supplier")
               else (change.lead_name or "the lead") if c.answer_from == "our_team"
               else "Sales or Project Management")
        return f"#{c.id} question '{c.note}': waiting for {who} to answer"

    @staticmethod
    def legacy_only_keys(dept_name: Optional[str]) -> set:
        """Keys only the earlier checklist asked this department."""
        return ({i[0] for i in checklist.LEGACY_ITEMS}
                - checklist.keys_for(dept_name))

    @staticmethod
    def _started_on_legacy_checklist(dept_name: Optional[str],
                                     stored: Optional[dict]) -> bool:
        """True when the answers already stored on the row (its answer or
        its kept draft) carry a key only the earlier checklist asked. The
        incoming payload is not read: it is what is being judged. A draft
        only keeps a legacy key the row already carried (save_draft)."""
        legacy_only = ChangeService.legacy_only_keys(dept_name)

        def keys(entries) -> set:
            return {e.get("key") for e in entries or []
                    if isinstance(e, dict) and e.get("key")}

        stored = stored or {}
        found = keys(stored.get("impacts"))
        # A kept draft: details["draft"]["data"]["details"]["impacts"].
        data = (stored.get("draft") or {}).get("data") \
            if isinstance(stored.get("draft"), dict) else None
        det = data.get("details") if isinstance(data, dict) else None
        if isinstance(det, dict) and isinstance(det.get("impacts"), list):
            found |= keys(det["impacts"])
        return bool(found & legacy_only)

    @staticmethod
    async def served_objects(
        session: AsyncSession, part_ids: list[int],
    ) -> dict[str, list[tuple]]:
        """item_category -> [(part, via_part_id)]: the given parts themselves
        plus everything serving them through part relations (tools, and one
        hop further through the tools: stations, EOAT, gauges). Shared by
        the assessment object buckets and the engineering review's
        department list (spec §17a decision 3)."""
        impacted_ids = list(dict.fromkeys(part_ids))

        async def _step(part_ids: list[int]) -> dict[int, set[int]]:
            """part_id -> everything related to it, in either direction. A tool
            *produces* an article, a gauge *checks* it, equipment *assembles*
            it, and serves/feeds run either way — the direction is a label, not
            a filter."""
            if not part_ids:
                return {}
            rows = (await session.execute(
                select(PartRelation).where(
                    PartRelation.from_part_id.in_(part_ids)
                    | PartRelation.to_part_id.in_(part_ids)))).scalars().all()
            out: dict[int, set[int]] = {}
            wanted = set(part_ids)
            for r in rows:
                if r.from_part_id in wanted:
                    out.setdefault(r.from_part_id, set()).add(r.to_part_id)
                if r.to_part_id in wanted:
                    out.setdefault(r.to_part_id, set()).add(r.from_part_id)
            return out

        # found[part_id] = the impacted part it was reached through.
        found: dict[int, int] = {}
        hop1 = await _step(impacted_ids)
        for pid in impacted_ids:
            for other in hop1.get(pid, ()):
                found.setdefault(other, pid)

        wanted = set(found) | set(impacted_ids)
        parts = {p.id: p for p in (await session.execute(
            select(Part).where(Part.id.in_(wanted)))).scalars().all()} if wanted else {}

        # Second hop, through the tools. Stations, EOAT and gauges are numbered
        # against the TOOL they serve, not the article it produces — so a
        # one-hop walk from the impacted articles finds the tools and stops
        # just short of everything Manufacturing Engineering and APQP own.
        tool_ids = [pid for pid, part in parts.items()
                    if part.item_category == "tool" and pid in found]
        for tid, others in (await _step(tool_ids)).items():
            for other in others:
                found.setdefault(other, found[tid])
        missing = set(found) - set(parts)
        if missing:
            parts.update({p.id: p for p in (await session.execute(
                select(Part).where(Part.id.in_(missing)))).scalars().all()})

        # An impacted article is its own via, so Development sees the parts
        # themselves rather than a derived list.
        by_category: dict[str, list[tuple]] = {}
        for pid in impacted_ids:
            part = parts.get(pid)
            if part is not None:
                by_category.setdefault(part.item_category, []).append((part, pid))
        for other_id in sorted(found):
            if other_id in impacted_ids:
                continue
            other = parts.get(other_id)
            if other is not None:
                by_category.setdefault(other.item_category, []).append(
                    (other, found[other_id]))

        return by_category

    @staticmethod
    async def assessment_objects(
        session: AsyncSession, change: ChangeRequest,
    ) -> list[dict]:
        """Per-routed-department buckets of the objects that department
        assesses, derived from the impacted set. Four queries regardless of how
        many parts or departments are involved."""
        from app.models.workflow import Department

        # Routed departments = the ones carrying an assessment row on this
        # change. Ordered by stage then name so the buckets read like the
        # routing does.
        routed = {}
        for a in change.assessments:
            routed.setdefault(a.department_id, a.stage_order or 0)
        if not routed:
            return []
        names = {d.id: d.name for d in (await session.execute(
            select(Department).where(Department.id.in_(routed)))).scalars().all()}

        by_category = await ChangeService.served_objects(
            session, [i.part_id for i in change.impacted_items])

        out = []
        for dept_id in sorted(routed, key=lambda d: (routed[d], names.get(d, ""))):
            name = names.get(dept_id)
            objects = []
            seen = set()
            for category in ChangeService._DOMAIN_BY_DEPARTMENT.get(name, ()):
                for part, via in by_category.get(category, []):
                    if part.id in seen:
                        continue
                    seen.add(part.id)
                    objects.append({
                        "type": ChangeService._OBJECT_TYPE_BY_CATEGORY[category],
                        "id": part.id,
                        "number": part.part_number,
                        "name": part.name,
                        "via_part_id": via,
                    })
            out.append({
                "department_id": dept_id,
                "department_name": name,
                "objects": objects,
            })
        return out

    @staticmethod
    def pending_info_request(change: ChangeRequest):
        """The needs_info decision still waiting on an answer, or None.

        Single source of truth for "this change is stuck asking a question":
        the per-change my-action and the Sales my-task row both read it, so the
        two can never disagree about whether the loop is still open. Cleared by
        a follow-up meeting that reaches a real decision."""
        if change.status not in SCOPING_STATUSES:
            return None
        if any(m.decision in ("proceed", "reject") for m in change.meetings):
            return None
        asked = [m for m in change.meetings if m.decision == "needs_info"]
        return asked[-1] if asked else None

    @staticmethod
    async def seed_impacted_from_relations(
        session: AsyncSession, change: ChangeRequest, user_id: int,
    ) -> int:
        """For every currently-impacted part, pull in related parts (produces/checks/
        assembles) that are not yet impacted. Returns count added."""
        existing = {i.part_id for i in change.impacted_items}
        added = 0
        for part_id in list(existing):
            result = await session.execute(
                select(PartRelation).where(
                    (PartRelation.from_part_id == part_id) | (PartRelation.to_part_id == part_id)
                )
            )
            for rel in result.scalars().all():
                other = rel.to_part_id if rel.from_part_id == part_id else rel.from_part_id
                if other not in existing:
                    existing.add(other)
                    await ChangeService.add_impacted_item(
                        session, change, other, user_id,
                        impact_note=f"Linked via '{rel.relation_type}'",
                    )
                    added += 1
        return added

    @staticmethod
    async def ensure_assessments(
        session: AsyncSession, change: ChangeRequest, user_id: int,
    ) -> None:
        from app.services.change_routing_service import ChangeRoutingService
        await ChangeRoutingService.build_routing(session, change, user_id)

    @staticmethod
    async def submit_assessment(
        session: AsyncSession, change: ChangeRequest, department_id: int,
        verdict: str, user_id: int, *, cost_impact=None, lead_time_impact_days=None,
        conditions=None, notes=None, responsible_id=None, effort_hours=None,
        details: Optional[dict] = None,
    ) -> ChangeAssessment:
        if verdict not in ASSESSMENT_VERDICTS:
            raise ChangeError(f"Invalid verdict '{verdict}'")
        # Only the department answers for itself (or an admin). Blocking R/A
        # rows get this from WorkflowService.complete_task; S/C letters,
        # unlinked rows and bare submits never reach the engine, so the same
        # guard is applied here, for every path, before anything is written.
        from app.services.workflow_service import WorkflowService
        actor = await session.get(User, user_id)
        if actor is None:
            raise ChangeError("Actor not found")
        if actor.effective_role != "admin" and not await WorkflowService.actor_in_department(
                session, actor, department_id):
            raise RightsForbidden(
                "Only members of the assessed department (or an admin) may "
                "submit its assessment")
        # Soft hold: a department that flagged an open concern on this change
        # cannot sign its own answer off until that point is withdrawn with a
        # resolution note. Scoped to this one department — nobody else's
        # assessment, the change status and the deadlines are untouched.
        # Scoping-phase attribution cannot reach here: an open concern blocks
        # the 'proceed' decision, so no change enters assessment carrying one.
        # Risks are excluded on purpose: a department submits its verdict WITH
        # its open risks — that is what the register is for. Holding the submit
        # on them would force people to withdraw a risk they still believe in
        # just to get past the button.
        # C33 "same as #n": a co-owning department is held like the
        # raised-for one (HARD #10, own check items at the own submit).
        held = [c for c in (await session.execute(
            select(ChangeConcern).where(
                ChangeConcern.change_id == change.id,
                ChangeConcern.kind != "risk",
                ChangeConcern.withdrawn_at.is_(None),
                ChangeConcern.resolved_by_meeting_id.is_(None),
                ChangeConcern.retracted_at.is_(None),
            ))).scalars().all() if department_id in c.owner_department_ids]
        if held:
            if not cm_switches.on("ASSESSMENT_V2"):
                points = "; ".join(f"#{c.id} ({c.kind}): {c.note}" for c in held)
                raise ChangeError(
                    "This department has open concerns on the change: resolve "
                    f"them before submitting its assessment: {points}")
            raise ChangeError(
                "Not yet: this department's open questions and check items hold "
                "its submit: "
                + "; ".join(ChangeService._hold_line(change, c) for c in held))
        # The row write below completes the engine task and may advance the
        # stage and repair it: take the instance lock first, the one lock
        # order every routing write path keeps.
        from app.services.change_routing_service import ChangeRoutingService
        await ChangeRoutingService.lock_instance(session, change.id)
        result = await session.execute(
            select(ChangeAssessment).where(
                (ChangeAssessment.change_id == change.id)
                & (ChangeAssessment.department_id == department_id)
            )
        )
        rows = result.scalars().all()
        # A department may hold assessment rows across several stages (e.g. R in
        # stage 1, A in stage 2). Target the currently-actionable one deterministically
        # via effective_status (which reads execution state through the linked engine
        # task): prefer the lowest-stage effectively-'active' row, else the lowest-stage
        # effectively-'pending' row. Rows whose task is already completed read
        # 'submitted'/'waived' and are done, so they are never re-targeted — even
        # though their own raw status column stays 'pending'.
        open_rows = [r for r in rows if r.effective_status not in ("submitted", "waived")]
        if open_rows:
            a = min(open_rows, key=lambda r: (r.effective_status != "active", r.stage_order))
        elif not rows:
            # No routing row at all: tolerate a bare submit (pre-routing behaviour).
            a = ChangeAssessment(change_id=change.id, department_id=department_id)
            session.add(a)
        else:
            raise ChangeError("no open assessment for this department")
        # A "not feasible" is the answer that stops a change dead, and it is
        # the one the customer will ask to see in writing. So it arrives with
        # the document that explains it: specifically a change_ppt filed
        # against THIS assessment (the open row being answered, the one the
        # document check below and the form read), because that is the deck
        # the customer is actually shown. A moldflow report proves the
        # department did the work; it is not the thing that gets sent out.
        # Every other verdict is ungated: evidence stays "if needed".
        if (cm_switches.ASSESSMENT_HOURS_REQUIRED and cm_switches.on("ASSESSMENT_V2")
                and not (effort_hours or 0) > 0):
            # Christoph 2026-11-08: no submit without the hours it took
            # (typed now, or already on the standing effort row)
            from app.models.change_cost import CostingPosition
            booked = (await session.execute(
                select(func.coalesce(func.sum(CostingPosition.hours), 0)).where(
                    CostingPosition.change_id == change.id,
                    CostingPosition.department_id == department_id,
                    CostingPosition.kind == "internal_effort"))).scalar() or 0
            if not float(booked) > 0:
                # one place to book (Christoph 2026-11-08): hours booked on
                # the change for this department count too
                from app.models.change_impl import ImplementationBooking
                booked = (await session.execute(
                    select(func.coalesce(func.sum(ImplementationBooking.hours), 0)).where(
                        ImplementationBooking.change_id == change.id,
                        ImplementationBooking.department_id == department_id))).scalar() or 0
            if not float(booked) > 0:
                raise ChangeError(
                    "Log the hours you spent on this assessment before you submit")
        if (verdict == "feasible_with_conditions" and cm_switches.on("ASSESSMENT_V2")
                and len((conditions or "").strip()) < 5):
            # spec §4 "Feasible if...": the condition, in words
            raise ChangeError(
                "Feasible with conditions: say the condition (what must be true, "
                "e.g. 'if the tool is free in week 44')")
        if verdict == "not_feasible":
            decks = 0
            if a.id is not None:
                decks = (await session.execute(
                    select(func.count()).select_from(ChangeAttachment).where(
                        ChangeAttachment.change_id == change.id,
                        ChangeAttachment.assessment_id == a.id,
                        ChangeAttachment.kind == "change_ppt"))).scalar() or 0
            if not decks:
                raise ChangeError(
                    "Not feasible requires the explanation document (PPT) for "
                    "the customer: attach it to this assessment as a "
                    "'change_ppt'")
        # A Yes on a checklist row that owes documents (external modification:
        # the change presentation and the change RFQ) is not a finished answer
        # until they are filed against THIS assessment, told apart by their
        # attachment kind. Judged on the answer being submitted (else the one
        # stored); a draft saves without them, only the submit is held. A
        # department that said "not impacted" answered nothing below it.
        answer = details if isinstance(details, dict) else a.details_dict
        if answer.get("impacted") is not False:
            filed: set = set()
            filed_by_case: dict = {}
            if a.id is not None:
                for k, ref in (await session.execute(
                        select(ChangeAttachment.kind, ChangeAttachment.case_ref).where(
                            ChangeAttachment.change_id == change.id,
                            ChangeAttachment.assessment_id == a.id))).all():
                    filed.add(k)
                    if ref:
                        filed_by_case.setdefault(ref, set()).add(k)
            dept = await session.get(Department, department_id)
            owed = checklist.missing_documents(
                answer.get("impacts"), filed, dept.name if dept else None,
                filed_by_case=filed_by_case)
            if owed:
                raise ChangeError("; ".join(owed))
        a.verdict = verdict
        a.cost_impact = cost_impact
        a.lead_time_impact_days = lead_time_impact_days
        a.conditions = conditions
        a.notes = notes
        a.responsible_id = responsible_id
        a.effort_hours = effort_hours
        if effort_hours and effort_hours > 0 and cm_switches.on("ASSESSMENT_V2"):
            # the standing "Assessment effort" row in costing shows the same hours
            from app.services.costing_position_service import CostingPositionService
            actor = await session.get(User, user_id)
            try:
                await CostingPositionService.create_position(
                    session, change, {"department_id": department_id,
                                      "kind": "internal_effort",
                                      "label": "Internal effort: time spent on assessment (h)",
                                      "hours": float(effort_hours)}, actor)
            except Exception:   # never let the costing mirror block the submit
                pass
        if details is not None:
            if not isinstance(details, dict):
                raise ChangeError("Assessment details must be an object")
            await ChangeService._validate_impacts(
                session, department_id, details, stored=a.details_dict)
            details.pop("draft", None)
            # A3-06: the new answer ends a send-back (a client echoing the
            # marker does not keep it)
            details.pop("sent_back", None)
            a.details = json.dumps(details)
        elif cm_switches.on("ASSESSMENT_V2"):
            # A bare verdict is judged on the answer the row already holds
            # (a reopened assessment's earlier answer); none -> refused.
            kept = {k: v for k, v in a.details_dict.items()
                    if k not in ("draft", "sent_back")}
            await ChangeService._validate_impacts(
                session, department_id, kept, stored=a.details_dict)
        if details is None and ("draft" in a.details_dict
                                or "sent_back" in a.details_dict):
            # The submit is the answer; an unfinished draft (and a send-back,
            # A3-06) ends with it.
            kept = a.details_dict
            kept.pop("draft", None)
            kept.pop("sent_back", None)
            a.details = json.dumps(kept) if kept else None
        a.submitted_at = datetime.utcnow()
        a.submitted_by = user_id
        # Doing the work IS taking it. There is no claim step in front of an
        # assessment — the department owes the answer either way — so the
        # person who submits becomes the owner of record if nobody had put
        # their name on it. Without this the finished row reads "unassigned",
        # which is the one thing it certainly is not. An existing owner (a
        # deliberate assignment, or an accept) is never overwritten.
        #
        # Assigned through the relationship rather than the id column so the
        # name the response serializes is right in this same session — the
        # already-loaded `owner` would otherwise stay the None it was loaded as.
        submitter = await session.get(User, user_id)
        if a.owner_id is None:
            a.owner = submitter
        if a.accepted_at is None:
            a.accepted_at = a.submitted_at
        await session.flush()
        # Blocking (R/A) rows linked to an engine task complete that task, which
        # drives stage advancement through the workflow engine. S/C rows and any
        # unlinked row (a future stage whose task does not exist yet, or a legacy
        # bare-submit row) are payload-only: mark the row submitted directly.
        if a.rasic_letter in BLOCKING_LETTERS and a.wf_instance_task_id is not None:
            from app.services.workflow_service import WorkflowService
            from app.models.workflow import WfInstanceTask
            # R/A rows read their owner through the linked task, so the stamp
            # has to land there too — set before completing, while the task is
            # still active and the engine's own guards still apply.
            task = await session.get(WfInstanceTask, a.wf_instance_task_id)
            if task is not None and task.owner_id is None:
                task.owner = submitter
                if task.accepted_at is None:
                    task.accepted_at = a.submitted_at
                await session.flush()
            await WorkflowService.complete_task(
                session, a.wf_instance_task_id, "approved",
                notes or f"Assessment: {verdict}", user_id)
            advanced = True
        else:
            a.status = "submitted"   # S/C payload-only; unlinked legacy rows too
            advanced = False
        await session.flush()
        await ChangeService.append_changelog(
            session, change, "assessment_submitted",
            f"Assessment for dept {department_id}: {verdict}", user_id,
            field_name="verdict", new_value=verdict,
            for_department_id=department_id,
        )
        if cm_switches.on("ASSESSMENT_V2"):
            # Christoph 2026-11-08: each modification case is a costing line
            from app.services.checklist_positions import carry_cases
            from app.models.workflow import Department as _Dept
            _d = await session.get(_Dept, department_id)
            n = await carry_cases(session, change, a, _d.name if _d else None, user_id)
            if n:
                await ChangeService.append_changelog(
                    session, change, "cost_lines_seeded",
                    f"{n} costing line{'s' if n != 1 else ''} carried from the "
                    f"assessment of dept {department_id}", user_id,
                    for_department_id=department_id)
        if advanced:
            # Completing the task may have started the next stage: a
            # deviation-added row there gets its task now.
            from app.services.change_routing_service import ChangeRoutingService
            await ChangeRoutingService.repair_stage_tasks(session, change, None)
        return a

    @staticmethod
    async def _get_assessment(session: AsyncSession, change: ChangeRequest,
                              assessment_id: int) -> ChangeAssessment:
        a = await session.get(ChangeAssessment, assessment_id)
        if a is None or a.change_id != change.id:
            raise ChangeError("Assessment not found on this change")
        # Execution state lives on the linked engine task for R/A rows (Phase E);
        # the row itself may sit at "pending" while its task is active.
        if a.effective_status != "active":
            raise ChangeError("Assessment is not active")
        return a

    @staticmethod
    async def accept_assessment(session: AsyncSession, change: ChangeRequest,
                                assessment_id: int, user) -> ChangeAssessment:
        from app.services.workflow_service import WorkflowService
        a = await ChangeService._get_assessment(session, change, assessment_id)
        if a.wf_instance_task_id is not None and a.rasic_letter in BLOCKING_LETTERS:
            # Linked R/A row: the engine task is the source of truth for
            # execution state — delegate ownership to it.
            from app.services.workflow_service import TaskAcceptForbidden
            try:
                await WorkflowService.accept_task(session, a.wf_instance_task_id, user)
            except TaskAcceptForbidden as e:
                raise AcceptForbidden(str(e))
            except ValueError as e:
                raise ChangeError(str(e))
        else:
            # Legacy/unlinked fallback (e.g. routing-deviation rows).
            if user.effective_role != "admin" and not await WorkflowService.actor_in_department(
                    session, user, a.department_id):
                raise AcceptForbidden("Only members of the assessed department may accept")
            if a.owner_id is not None and a.owner_id != user.id:
                raise ChangeError("Assessment is already owned by another user")
            a.owner_id = user.id
            a.accepted_at = datetime.utcnow()
        await session.flush()
        await ChangeService.append_changelog(
            session, change, "assessment_accepted",
            f"Assessment {a.id} accepted", user.id,
            new_value={"assessment_id": a.id, "owner_id": user.id})
        return a

    @staticmethod
    async def assign_assessment(session: AsyncSession, change: ChangeRequest,
                                assessment_id: int, assignee_id: int,
                                actor) -> ChangeAssessment:
        from app.services.workflow_service import WorkflowService
        a = await ChangeService._get_assessment(session, change, assessment_id)
        if a.wf_instance_task_id is not None and a.rasic_letter in BLOCKING_LETTERS:
            # Linked R/A row: delegate to the engine task. WorkflowService
            # .assign_task authorizes admin-or-department-member, with the
            # same change-lead carve-out as set_task_due_date, mirroring the
            # legacy "change lead may assign" allowance below.
            from app.services.workflow_service import TaskAssignForbidden
            try:
                await WorkflowService.assign_task(
                    session, a.wf_instance_task_id, assignee_id, actor)
            except TaskAssignForbidden as e:
                raise AssignForbidden(str(e))
            except ValueError as e:
                raise ChangeError(str(e))
        else:
            from app.services.change_people import holds_lead
            from app.services.meeting_service import MeetingService
            # D2b: Project Management can always reassign
            allowed = (actor.effective_role == "admin" or holds_lead(change, actor)
                       or await WorkflowService.actor_in_department(
                           session, actor, a.department_id)
                       or await MeetingService.user_is_pm_member(session, actor))
            if not allowed:
                raise AssignForbidden(
                    "Only an admin, the change lead, Project Management or a "
                    "department member may assign")
            assignee = await session.get(User, assignee_id)
            if assignee is None or not assignee.is_active:
                raise ChangeError("Assignee not found or inactive")
            if not await WorkflowService._is_department_member(
                    session, assignee_id, a.department_id):
                raise ChangeError("Assignee must be a member of the assessed department")
            a.owner_id = assignee_id
            a.accepted_at = None
        await session.flush()
        await ChangeService.append_changelog(
            session, change, "assessment_assigned",
            f"Assessment {a.id} assigned to user {assignee_id}", actor.id,
            new_value={"assessment_id": a.id, "owner_id": assignee_id})
        if assignee_id != actor.id:
            from app.services.notification_service import NotificationService
            await NotificationService.notify_users(
                session, [assignee_id],
                title=f"Assessment assigned: {change.change_number}",
                link=f"/changes/{change.id}", kind="task_assigned")
        return a

    @staticmethod
    async def set_assessment_due_date(session: AsyncSession, change: ChangeRequest,
                                      assessment_id: int, due_date: datetime,
                                      actor) -> ChangeAssessment:
        from app.services.workflow_service import WorkflowService
        a = await ChangeService._get_assessment(session, change, assessment_id)
        old = a.effective_due_date.isoformat() if a.effective_due_date else None
        if a.wf_instance_task_id is not None and a.rasic_letter in BLOCKING_LETTERS:
            # Linked R/A row: delegate to the engine task, which already
            # authorizes against the change lead for change-scoped instances.
            try:
                await WorkflowService.set_task_due_date(
                    session, a.wf_instance_task_id, due_date, actor)
            except ValueError as e:
                from app.services.workflow_service import TaskRightsForbidden
                raise (RightsForbidden if isinstance(e, TaskRightsForbidden)
                       else ChangeError)(str(e))
        else:
            from app.services.change_people import holds_lead
            if actor.effective_role != "admin" and not holds_lead(change, actor):
                raise RightsForbidden("Only the change lead or an admin may set due dates")
            a.due_date = due_date
        await session.flush()
        await ChangeService.append_changelog(
            session, change, "assessment_due_date_set",
            f"Assessment {a.id} due date set", actor.id,
            old_value={"due_date": old},
            new_value={"assessment_id": a.id, "due_date": due_date.isoformat()})
        return a

    @staticmethod
    async def carrier_people(
        session: AsyncSession, change: ChangeRequest, to_customer: bool,
        user_id: Optional[int], *, set_owner: bool = True, move_lead: bool = True,
    ) -> None:
        """Who carries the change once its cost carrier moves (PATCH and the
        scoping room's carrier alike). C10: an internal change has no Sales
        owner; a customer change gets the project's Sales contact. Spec §0
        [R4]: a customer change is led by the project PM, the same as the
        PPAP flip; with no PM on the project the lead stays."""
        if not to_customer:
            change.sales_owner_id = None
            return
        if change.sales_owner_id is None and set_owner:
            change.sales_owner_id = await ChangeService.default_sales_owner_id(
                session, change.project_id, True, change.origin)
            actor = await session.get(User, user_id) if user_id is not None else None
            if (change.sales_owner_id is None and actor is not None
                    and await ChangeService.member_of(session, actor, "Sales")):
                # A6-04 (C10): no project Sales contact: the Sales member
                # who made it a customer change owns the customer side
                change.sales_owner_id = user_id
        if not move_lead:
            return
        from app.services.project_team_service import ProjectTeamService
        pm = await ProjectTeamService.responsible_user_id(
            session, change.project_id, "Project Manager")
        if pm is not None and pm != change.lead_id:
            await ChangeService.append_changelog(
                session, change, "lead_changed",
                f"Change lead {change.lead_id} -> {pm} (customer change: "
                "the project PM leads)", user_id,
                field_name="lead_id", old_value=change.lead_id, new_value=pm)
            change.lead_id = pm

    @staticmethod
    async def carrier_move_refusal(
        session: AsyncSession, change: ChangeRequest, user: User,
        to_customer: bool,
    ) -> Optional[str]:
        """P3 / [R4]: who may move the cost carrier (PATCH customer_relevant
        and the scoping room's carrier). To customer: a starter (Project
        Management, admin) or Sales, lead or not, never an engineering lead.
        Back to internal drops the Sales contact: an admin, a starter, Sales
        or a Project Management member. None = allowed. Sales no longer
        starts changes (migration 152) but keeps its say on who pays: it is
        named here, no longer through can_start_change."""
        if bool(change.customer_relevant) == to_customer:
            return None
        starter_or_sales = (
            await ChangeService.user_can_start_change(session, user)
            or await ChangeService.member_of(session, user, "Sales"))
        if to_customer:
            if starter_or_sales:
                return None
            return ("Only Sales, Project Management or an admin may make this "
                    "a customer change")
        if user.effective_role == "admin" or starter_or_sales:
            return None
        from app.services.meeting_service import MeetingService
        if await MeetingService.user_is_pm_member(session, user):
            return None
        return ("Only the change lead in Sales or Project Management, or an "
                "admin, may make this an internal change")

    @staticmethod
    async def update_change(
        session: AsyncSession, change: ChangeRequest, user_id: int, **fields,
    ) -> ChangeRequest:
        allowed = {
            "title", "reason", "description", "priority", "change_type", "lead_id",
            "estimated_cost", "quoted_price", "pnl_note", "timing_milestone_id",
            "issuer", "is_series", "cm_internal", "cm_external",
            "implementation_mode", "customer_relevant", "car_line",
            "sales_owner_id",
            # §2: urgent reason + evidence; internal problem and target
            "urgent_reason", "urgent_evidence", "problem_value", "problem_unit",
            "target_value",
        }
        from app.services import capture_rules
        # §2: the urgent rule is checked when the urgency itself moves
        # (priority, reason, evidence) or the need-by moves during capture
        # or scoping; a later release-deadline move of a legacy critical
        # change is a deadline edit, not an urgent capture.
        def _moves(k: str) -> bool:
            return k in fields and fields[k] != getattr(change, k, None)
        touches_urgent = (
            any(_moves(k) for k in ("priority", "urgent_reason", "urgent_evidence"))
            or (_moves("release_due_date")
                and change.status in ("captured", "scoping")))

        # Validate implementation_mode before applying any changes
        impl_mode = fields.get("implementation_mode")
        if impl_mode is not None and impl_mode not in IMPLEMENTATION_MODES:
            raise ChangeError(
                f"Invalid implementation_mode '{impl_mode}'. "
                f"Allowed: {', '.join(IMPLEMENTATION_MODES)}"
            )

        # customer_relevant may only be changed during capture/scoping, once
        # the change has moved on (costing, quoted, etc.) it has already
        # driven downstream gates/pricing decisions. Idempotent PATCHes
        # (same value) are allowed at any status.
        cust_rel = fields.get("customer_relevant")
        from app.services import mother_plants as mp
        if cust_rel and mp.is_mother_plant(change):
            raise ChangeError(
                f"A change from {mp.plant_name(change)} is not customer relevant "
                f"here: {mp.plant_name(change)} handles the customer")
        if (
            cust_rel is not None
            and cust_rel != change.customer_relevant
            and change.status not in ("captured", "scoping")
        ):
            raise ChangeError(
                "Customer-relevant can only be changed during capture or scoping"
            )
        if cust_rel is False and change.customer_relevant:
            # HARD #7: a flip (ppap 'yes', a customer index) goes back to
            # internal only by Sales' 'notification only'
            from app.services.ppap_decision_service import back_to_internal_refusal
            why = back_to_internal_refusal(change)
            if why:
                raise ChangeError(why)
        if cust_rel is not None and not mp.is_mother_plant(change):
            change.origin = "customer" if cust_rel else "internal"
            await ChangeService.carrier_people(
                session, change, bool(cust_rel), user_id,
                set_owner="sales_owner_id" not in fields,
                move_lead=(bool(cust_rel) and not change.customer_relevant
                           and fields.get("lead_id") is None))

        # Sales-settable deadline: handled before the generic loop (not part
        # of the plain-attribute `allowed` whitelist) so an explicit null
        # (clear the deadline) is honored rather than skipped by the `v is
        # not None` guard below.
        # A PATCH that moves nothing writes nothing: no changelog, no audit.
        changed = False
        if ("required_by_date" in fields
                and fields["required_by_date"] == change.required_by_date
                and fields.get("required_by_reason",
                               change.required_by_reason) == change.required_by_reason):
            fields.pop("required_by_date")
            fields.pop("required_by_reason", None)
        if "required_by_date" in fields:
            changed = True
            new_date = fields.pop("required_by_date")
            old = change.required_by_date
            # The quote deadline is a capture-time commitment. Once the change
            # has left capture the whole team is planning against it, so moving
            # it is a pushback that must say why — in the same PATCH, and on
            # its own changelog action so the audit trail tells a post-capture
            # push apart from capture-time entry.
            pushback = change.status != "captured" and new_date != old
            if pushback and not (fields.get("required_by_reason") or "").strip():
                raise ChangeError(
                    "Changing the quote deadline after capture requires a "
                    "pushback reason (required_by_reason)")
            change.required_by_date = new_date
            # Reason only changes when the request explicitly carries it —
            # a date-only PATCH must not wipe the stored justification.
            if "required_by_reason" in fields:
                change.required_by_reason = fields.pop("required_by_reason")
            reason = change.required_by_reason
            change.required_by_set_by = user_id
            change.required_by_set_at = datetime.utcnow()
            await ChangeService.append_changelog(
                session, change,
                "quote_deadline_pushback" if pushback else "deadline_set",
                f"Quote deadline {old} -> {new_date}", user_id,
                field_name="required_by_date",
                old_value=str(old) if old else None,
                new_value=str(new_date) if new_date else None, notes=reason)

        # Release deadline: born at acceptance / internal approval (Tasks 3-4);
        # PATCH only ever *moves* it, with the same audited-set pattern.
        if ("release_due_date" in fields
                and fields["release_due_date"] == change.release_due_date
                and fields.get("release_due_reason",
                               change.release_due_reason) == change.release_due_reason):
            fields.pop("release_due_date")
            fields.pop("release_due_reason", None)
        if ("release_due_date" in fields and change.release_due_date is None
                and fields["release_due_date"] is not None
                and (fields.get("priority") or change.priority) == "critical"
                and capture_rules.v2() and capture_rules._plain(change)):
            # §2: an urgent change's need-by IS the release deadline, set at capture
            changed = True
            new_date = fields.pop("release_due_date")
            reason = fields.pop("release_due_reason", None) or "Need-by (urgent)"
            await ChangeService._apply_release_deadline(
                session, change, new_date, reason, user_id)
        if "release_due_date" in fields:
            changed = True
            new_date = fields.pop("release_due_date")
            if change.release_due_date is None:
                raise ChangeError(
                    "Release deadline is first set at customer acceptance "
                    "or internal cost approval")
            if new_date is None:
                raise ChangeError("Release deadline cannot be cleared")
            reason = (fields.pop("release_due_reason")
                      if "release_due_reason" in fields else None)
            # The release deadline is what the customer was promised and what
            # "implemented on time" is measured against: moving it says why,
            # in the same PATCH, like a quote-deadline pushback (F-02).
            if new_date != change.release_due_date and not (reason or "").strip():
                raise ChangeError(
                    "Moving the release deadline requires a reason "
                    "(release_due_reason)")
            await ChangeService._apply_release_deadline(
                session, change, new_date, reason, user_id)

        plain_changed = False
        plain_fields: list[str] = []
        for k, v in fields.items():
            if k in allowed and v is not None and getattr(change, k) != v:
                setattr(change, k, v)
                plain_changed = True
                plain_fields.append(k)
        # C10: an internal change has no Sales contact, whatever the PATCH sent.
        if not change.customer_relevant:
            change.sales_owner_id = None
        # §2: an urgent change names its need-by, reason and evidence
        if touches_urgent:
            why = capture_rules.urgent_refusal(change)
            if why:
                raise ChangeError(why)
            if change.priority == "critical":
                await ChangeService.notify_urgent(session, change, user_id)

        # Handle affected_plant_ids (replace-set semantics; [] clears all)
        if ("affected_plant_ids" in fields and fields["affected_plant_ids"] is not None
                and sorted(fields["affected_plant_ids"])
                != sorted(p.id for p in change.affected_plants)):
            from app.models.entities import Plant
            changed = True
            plant_ids = fields["affected_plant_ids"]
            # Only the change's own organization's plants: a foreign plant id
            # is refused as if it did not exist.
            org_id = None
            if change.project_id is not None:
                project = await session.get(Project, change.project_id)
                owner = await session.get(Plant, project.plant_id) if project else None
                org_id = owner.organization_id if owner else None
            plants = []
            for pid in plant_ids:
                plant = await session.get(Plant, pid)
                if plant is None or (org_id is not None
                                     and plant.organization_id != org_id):
                    raise ChangeError(f"Plant {pid} not found")
                plants.append(plant)
            old_ids = sorted(p.id for p in change.affected_plants)
            change.affected_plants = plants
            await session.flush()  # persist M2M rows before changelog query
            new_ids = sorted(plant_ids)
            await ChangeService.append_changelog(
                session, change, "affected_plants_updated",
                "Affected plants updated", user_id,
                field_name="affected_plant_ids",
                old_value=old_ids, new_value=new_ids,
            )

        if not (changed or plain_changed):
            return change
        change.updated_at = datetime.utcnow()
        await session.flush()
        if plain_changed:
            # esc P3-6: the history names what changed
            words = ", ".join(k.replace("_", " ") for k in plain_fields)
            await ChangeService.append_changelog(
                session, change, "metadata_updated",
                f"Change metadata updated: {words}" if words else "Change metadata updated",
                user_id, field_name=",".join(plain_fields)[:100] or None,
            )
        return change

    @staticmethod
    async def _apply_release_deadline(
        session: AsyncSession, change: ChangeRequest, new_date: datetime,
        reason: Optional[str], user_id: int,
    ) -> None:
        """Audited set/move of deadline #2 (the released-by commitment).
        Shared by acceptance, internal approval and PATCH so all three write
        the same `release_deadline_set` changelog row."""
        old = change.release_due_date
        change.release_due_date = new_date
        if reason is not None:
            change.release_due_reason = reason
        change.release_due_set_by = user_id
        change.release_due_set_at = datetime.utcnow()
        await ChangeService.append_changelog(
            session, change, "release_deadline_set",
            f"Release due {old} -> {new_date}", user_id,
            field_name="release_due_date",
            old_value=str(old) if old else None,
            new_value=str(new_date), notes=change.release_due_reason)

    @staticmethod
    async def record_customer_response(
        session: AsyncSession, change: ChangeRequest, response: str, user_id: int,
        *, release_due_date: Optional[datetime] = None,
        release_due_reason: Optional[str] = None,
        expired_override_reason: Optional[str] = None,
        answer: Optional[dict] = None, actor: Optional[User] = None,
    ) -> ChangeRequest:
        """The customer's answer to the offer. With COMMERCIAL_V2 (spec §7,
        C4, C12) `answer` carries the dialog: accepted needs evidence (a
        filed file or mail, or a PO number / reference) and, when an offer
        version went out, "PO matches vN exactly? yes / no (+ what differs)"
        and the confirmation of the total; still talking ('negotiating')
        names the next contact date (default +5 working days); declined
        names the customer's reference and rejects the change (the rejection
        letter takes over, C4)."""
        if response not in CUSTOMER_RESPONSES:
            raise ChangeError(f"Invalid customer response '{response}'")
        from app.services import cm_switches
        if cm_switches.on("COMMERCIAL_V2") and response != "pending":
            return await ChangeService._record_customer_answer(
                session, change, response, user_id, answer or {},
                release_due_date=release_due_date,
                release_due_reason=release_due_reason,
                expired_override_reason=expired_override_reason, actor=actor)
        # An acceptance is final: the price and the release deadline were
        # committed on it. A change of mind is a new change, not an edit.
        if change.customer_response == "accepted":
            from app.models.change_offer import ChangeOffer
            accepted = (await session.get(ChangeOffer, change.accepted_offer_id)
                        if change.accepted_offer_id else None)
            what = f"v{accepted.version}" if accepted is not None else "the quote"
            raise ChangeError(
                f"The customer accepted {what}; the answer cannot be changed")
        if change.status != "quoted":
            raise ChangeError(
                "The customer response is recorded while the quote is out "
                "(status 'quoted')")
        # Acceptance is the moment deadline #2 is born: the customer said yes,
        # so a released-by commitment must exist from here on.
        if (response == "accepted" and release_due_date is None
                and change.release_due_date is None):
            raise ChangeError(
                "Recording acceptance requires a release deadline (release_due_date)")
        # When the offer went out as a versioned document, the answer is an
        # answer to THAT version: an expired one is only accepted with a
        # reason on the record. Checked before anything is written.
        from app.services.offer_service import OfferService
        await OfferService.check_customer_response(
            session, change, response, expired_override_reason)
        await OfferService.apply_customer_response(
            session, change, response, user_id, expired_override_reason)
        change.customer_response = response
        change.customer_response_at = datetime.utcnow()
        change.customer_response_by = user_id
        if response == "accepted" and change.price_open:
            # HARD #9's exit: the customer accepted the offer that prices it.
            await ChangeService._close_price(
                session, change, change.accepted_offer_id,
                "Open price closed: the customer accepted the offer", user_id)
        if release_due_date is not None:
            await ChangeService._apply_release_deadline(
                session, change, release_due_date, release_due_reason, user_id)
        await session.flush()
        await ChangeService.append_changelog(
            session, change, "customer_response_recorded",
            f"Customer response: {response}", user_id,
            field_name="customer_response", new_value=response,
        )
        return change

    #: A filed customer mail or document (spec §0 Evidence, R4).
    CUSTOMER_FILE_KINDS = ("customer_email", "customer_file")

    @staticmethod
    async def customer_evidence_file(session: AsyncSession, change: ChangeRequest,
                                     attachment_id: int, *, from_customer: bool,
                                     actor_id: int, what: str):
        """The customer's mail or document filed on this change, as evidence
        of a customer act (spec §0, §2 R4). An internal upload ('general',
        e.g. the baseline drawing) counts only when the picker says it came
        from the customer: it is re-tagged 'customer_file', logged."""
        from app.models.change import ChangeAttachment
        att = await session.get(ChangeAttachment, int(attachment_id))
        if att is None or att.change_id != change.id:
            raise ChangeError(what)
        if att.kind in ChangeService.CUSTOMER_FILE_KINDS:
            return att
        if att.kind == "general" and from_customer:
            att.kind = "customer_file"
            await ChangeService.append_changelog(
                session, change, "attachment_retagged",
                f"'{att.filename}' marked as from the customer", actor_id,
                field_name="kind", old_value="general", new_value="customer_file")
            return att
        raise ChangeError(
            f"'{att.filename}' is not filed as the customer's: pick a customer "
            "mail or file, or confirm this file came from the customer")

    @staticmethod
    async def _answer_evidence(session: AsyncSession, change: ChangeRequest,
                               answer: dict, what: str,
                               example: str = "PO 4500123456", *,
                               user_id: Optional[int] = None) -> dict:
        """Evidence of a customer answer (spec §0 Evidence): a file or a
        customer mail filed on this change (attachment_id), or a reference
        (PO number, mail reference; >= 5 characters, no 'ok')."""
        from app.services.cm_rules import reference_refusal
        att_id = answer.get("attachment_id")
        if att_id:
            att = await ChangeService.customer_evidence_file(
                session, change, att_id, from_customer=bool(answer.get("from_customer")),
                actor_id=user_id if user_id is not None else change.raised_by,
                what="Pick a customer mail or a file filed on this change")
            return {"kind": "mail" if att.kind == "customer_email" else "file",
                    "attachment_id": att.id, "ref": att.filename}
        ref = (answer.get("ref") or "").strip()
        why = reference_refusal(ref, what, example)
        if why:
            raise ChangeError(why)
        return {"kind": "po" if answer.get("ref_is_po", True) else "ref",
                "ref": ref[:255]}

    @staticmethod
    async def _record_customer_answer(
        session: AsyncSession, change: ChangeRequest, response: str,
        user_id: int, answer: dict, *,
        release_due_date: Optional[datetime], release_due_reason: Optional[str],
        expired_override_reason: Optional[str], actor: Optional[User],
    ) -> ChangeRequest:
        """COMMERCIAL_V2 customer answer (spec §7): see record_customer_response."""
        from app.models.change_offer import ChangeOffer
        from app.services.offer_service import OfferService
        sent = await OfferService.latest_sent(session, change)
        if sent is not None and sent.kind == "supplement":
            # §6 [R4]: the Customer answer panel works on supplements in any status
            return await ChangeService._record_supplement_answer(
                session, change, sent, response, user_id, answer)
        if change.customer_response == "accepted":
            accepted = (await session.get(ChangeOffer, change.accepted_offer_id)
                        if change.accepted_offer_id else None)
            what = f"v{accepted.version}" if accepted is not None else "the quote"
            raise ChangeError(
                f"The customer accepted {what}; the answer cannot be changed")
        # §7a: started at risk, the customer's answer comes after approval
        at_risk = (change.start_at_risk_approved_at is not None
                   and change.status in ("approved", "in_implementation",
                                         "in_validation", "released"))
        if change.status != "quoted" and not at_risk:
            raise ChangeError(
                "The customer response is recorded while the quote is out "
                "(status 'quoted')")
        offer = await OfferService.latest_sent(session, change)
        now = datetime.utcnow()
        if response == "negotiating":
            from datetime import date as _date
            nxt = answer.get("next_contact")
            if isinstance(nxt, str) and nxt:
                nxt = _date.fromisoformat(nxt[:10])
            if isinstance(nxt, datetime):
                nxt = nxt.date()
            if nxt is None:
                from app.services.due_rules import CUSTOMER_CONTACT_WD, add_wd
                nxt = add_wd(now, CUSTOMER_CONTACT_WD).date()
            from app.utils.clock import business_today
            if nxt < business_today():
                raise ChangeError("The next contact date is in the past")
            change.customer_response = "negotiating"
            change.customer_response_at = now
            change.customer_response_by = user_id
            change.customer_next_contact = nxt
            await session.flush()
            await ChangeService.append_changelog(
                session, change, "customer_response_recorded",
                f"Customer response: still talking, next contact {nxt.isoformat()}",
                user_id, field_name="customer_response", new_value="negotiating",
                notes=(answer.get("note") or "").strip() or None)
            return change
        if response == "declined":
            evidence = await ChangeService._answer_evidence(
                session, change, {**answer, "ref_is_po": False},
                "The customer's reference for the decline (a filed mail or its "
                "reference)", "Mail 14 Oct from the buyer", user_id=user_id)
            version = f"offer v{offer.version}" if offer is not None else "the quote"
            await OfferService.apply_customer_response(
                session, change, "declined", user_id, None)
            if offer is not None:
                offer.accept_evidence = evidence
                offer.answered_at, offer.answered_by = now, user_id
            change.customer_response = "declined"
            change.customer_response_at = now
            change.customer_response_by = user_id
            change.customer_next_contact = None
            await session.flush()
            await ChangeService.append_changelog(
                session, change, "customer_response_recorded",
                f"Customer response: declined ({evidence['ref']})", user_id,
                field_name="customer_response", new_value="declined",
                notes=evidence["ref"])
            if at_risk:
                # §7a [R4]: declined after a start at risk: the work runs, the
                # price stays open: Absorb, or the run team puts it on hold
                await ChangeService.open_price(
                    session, change, f"Customer declined {version} after the start "
                    "at risk: the price stays open (Absorb or hold)", user_id)
                from app.services.notification_service import NotificationService
                await NotificationService.notify_once(
                    session, [i for i in (change.lead_id, change.sales_owner_id)
                              if i is not None and i != user_id],
                    kind="decision_needed", subject_key=f"declined_at_risk:{change.id}:{version}",
                    title=f"Customer declined {version} after the start at risk: "
                          f"absorb or hold: {change.change_number}"[:255],
                    body=evidence["ref"], link=f"/changes/{change.id}?tab=offer")
                return change
            # C4: no dead end: the change is rejected and the rejection
            # letter (Sales' send_rejection task) takes over
            await ChangeService.transition(
                session, change, "rejected", user_id,
                rejection_reason=f"Customer declined {version} ({evidence['ref']})")
            return change
        if at_risk and offer is None:
            # §7a / HARD #9: the exit is the customer's yes to a priced
            # version; started at risk with nothing sent there is none
            raise ChangeError(
                "Send the offer first: the customer accepts a priced version "
                "(Offer tab: Send)")
        # accepted: every missing part named at once (R6: one refusal, not four)
        missing: list[str] = []
        if release_due_date is None and change.release_due_date is None:
            missing.append(
                "Recording acceptance requires a release deadline (release_due_date)")
        try:
            evidence = await ChangeService._answer_evidence(
                session, change, answer,
                "The evidence of the customer's yes (the PO or mail filed on the "
                "change, or the PO number)", user_id=user_id)
        except ChangeError as e:
            missing.append(str(e))
            evidence = None
        if offer is not None:
            match = answer.get("po_match")
            if match not in ("yes", "no"):
                missing.append(
                    f"Say whether the PO matches offer v{offer.version} exactly "
                    "(yes / no)")
            differs = (answer.get("differs") or "").strip()
            if match == "no" and len(differs) < 5:
                missing.append(
                    "The PO differs: name the parts that differ and any other "
                    "P/Ns on it")
            if not answer.get("confirm_total"):
                missing.append(
                    f"Confirm the customer says yes to v{offer.version} at its "
                    "total (confirm_total)")
        if missing:
            raise ChangeError(" · ".join(missing))
        if offer is not None:
            evidence.update(po_match=match, differs=differs or None,
                            total=offer.total_one_time, version=offer.version)
            # spec §7: the index match is computed, a warning only
            frozen = {i.get("number"): i.get("index") or "" for i in
                      ((offer.data or {}).get("_snapshot") or {}).get("items") or []
                      if isinstance(i, dict)}
            # a snapshot names the customer number since audit P2-3, older
            # ones our part number: match either
            now_idx = {}
            for r in await OfferService.part_indexes(session, change):
                now_idx[r["number"]] = r["index"]
                if r.get("customer_number"):
                    now_idx[r["customer_number"]] = r["index"]
            evidence["index_changes"] = [
                {"number": n, "offer": frozen[n], "now": now_idx[n]}
                for n in frozen if n in now_idx and now_idx[n] != frozen[n]]
        await OfferService.check_customer_response(
            session, change, "accepted", expired_override_reason)
        # §7 [R4] price diff: a lower total than the last version sent needs
        # a reason pick + sentence; the OK of PM / Management follows
        drop = (await ChangeService.price_drop_state(session, change, offer)
                if offer is not None else None)
        if drop is not None:
            from app.services.cm_rules import (
                PRICE_DROP_REASONS, override_note_refusal)
            why = override_note_refusal(
                answer.get("price_drop_code"), answer.get("price_drop_note"),
                codes=PRICE_DROP_REASONS)
            if why:
                raise ChangeError(
                    f"{ChangeService.drop_text(drop)}: say why ({why})")
            evidence["price_drop"] = drop
        await OfferService.apply_customer_response(
            session, change, "accepted", user_id, expired_override_reason)
        if drop is not None:
            # §7a: started at risk the change is approved already: the OK
            # holds the open price (close, HARD #9) as on a supplement
            await ChangeService._ask_price_drop_ok(
                session, change, drop, answer["price_drop_code"],
                answer["price_drop_note"].strip(), user_id,
                to_status="closed" if at_risk else "approved")
        if offer is not None:
            offer.accept_evidence = evidence
            offer.answered_at, offer.answered_by = now, user_id
        change.customer_response = "accepted"
        change.customer_response_at = now
        change.customer_response_by = user_id
        change.customer_next_contact = None
        if at_risk and drop is not None:
            # until PM / Management OK the lower total
            await ChangeService.open_price(
                session, change, f"v{drop['version']} accepted below "
                f"v{drop['prev_version']}: the price stays open until the OK", user_id)
        elif change.price_open:
            await ChangeService._close_price(
                session, change, offer.id if offer is not None else None,
                "Open price closed: the customer accepted the offer", user_id)
        if release_due_date is not None:
            await ChangeService._apply_release_deadline(
                session, change, release_due_date, release_due_reason, user_id)
        await session.flush()
        await ChangeService.append_changelog(
            session, change, "customer_response_recorded",
            "Customer response: accepted"
            + (f" v{offer.version}" if offer is not None else "")
            + f" ({evidence['ref']})", user_id,
            field_name="customer_response", new_value="accepted",
            notes=evidence.get("differs"))
        from app.services.scope_change_service import ScopeChangeService
        await ScopeChangeService.on_customer_answer(session, change, offer, True, user_id)
        if offer is not None and evidence.get("po_match") == "no":
            await ChangeService._on_po_differs(session, change, offer, evidence, user_id)
        if offer is not None:
            await ChangeService._ask_resign(session, change, offer, user_id)
        await ChangeService.try_auto_approve(session, change, user_id)
        return change

    @staticmethod
    async def _close_price(session: AsyncSession, change: ChangeRequest,
                           settled_offer_id: Optional[int], text: str,
                           actor_id: int) -> bool:
        """HARD #9's exit for one settled version (the customer's yes, a
        lower total's OK): the open price closes, the estimate checks it
        priced settle and a pending Absorb is withdrawn (nothing left to
        absorb). A4-05: a card opened after approval that this version does
        not carry keeps it open (scope_change_service.card_holding_price),
        until its own supplement is accepted or absorbed. True: closed."""
        from app.services.cm_rules import ABSORB_RULE
        from app.services import scope_change_service as _scs
        await ChangeService._settle_estimate_checks(session, change)
        card = await _scs.card_holding_price(session, change, settled_offer_id)
        if card is not None:
            await ChangeService.append_changelog(
                session, change, "price_kept_open",
                f"{text.removeprefix('Open price closed: ')}; the price stays open "
                f"for scope change #{card.id} (its supplement is accepted or "
                "absorbed)", actor_id)
            return False
        change.price_open = False
        await ChangeService._load_deviations(session, change)
        for d in change.transition_deviations:
            if d.guard_key == ABSORB_RULE and d.status == "pending":
                d.status = "withdrawn"      # nothing left to absorb
        await ChangeService.append_changelog(
            session, change, "price_closed", text, actor_id,
            field_name="price_open", old_value=True, new_value=False)
        return True

    @staticmethod
    async def price_drop_state(session: AsyncSession, change: ChangeRequest,
                               offer=None) -> Optional[dict]:
        """§7 [R4]: the accepted offer (or `offer`, about to be accepted)
        against its baseline (drop_against). None when it is not lower
        (or there is nothing to compare: v1, no offer)."""
        from app.models.change_offer import ChangeOffer
        if offer is None:
            if change.accepted_offer_id is None:
                return None
            offer = await session.get(ChangeOffer, change.accepted_offer_id)
        if offer is None or offer.total_one_time is None:
            return None
        rows = (await session.execute(
            select(ChangeOffer).where(ChangeOffer.change_id == change.id))).scalars().all()
        return ChangeService.drop_against(rows, offer)

    @staticmethod
    def was_accepted(o) -> bool:
        """The customer said yes to this version: accepted, or accepted and
        then cleared by a newer version sent while quoted (superseded, the
        yes kept on record with its PO match)."""
        ev = o.accept_evidence if isinstance(o.accept_evidence, dict) else {}
        return o.status == "accepted" or (
            o.status == "superseded" and ev.get("po_match") in ("yes", "no"))

    @staticmethod
    def annual_effect(o) -> Optional[float]:
        """The recurring side of a version: piece price delta x annual
        volume (offer_service.compute_totals); None without a piece price."""
        from app.services.offer_service import _num
        pp = (o.data or {}).get("piece_price") if isinstance(o.data, dict) else None
        if not isinstance(pp, dict) or not pp.get("enabled"):
            return None
        piece = sum(_num(r.get("delta_per_piece")) for r in pp.get("rows") or []
                    if isinstance(r, dict))
        return round(piece * _num(pp.get("annual_volume")), 2)

    @staticmethod
    def drop_against(offers, offer) -> Optional[dict]:
        """§7 [R4] price diff, one rule for offers and supplements (A4-01):
        the baseline is the last accepted total; with nothing accepted yet,
        the highest of every version sent since the last acceptance (v1 at
        least), so an unanswered lower version in between never resets it.
        A supplement compares with the highest supplement sent since the
        last accepted version, else with zero (negative is a drop). DECIDED
        BY CLAUDE: a lower annual effect (piece price x volume) against the
        same baseline is a drop too. Pure: `offers` are every version of
        the change. None when nothing is lower."""
        supp = getattr(offer, "kind", None) == "supplement"
        before = sorted((o for o in offers
                         if o.id != offer.id and o.version < offer.version
                         and o.sent_at is not None),
                        key=lambda o: -o.version)
        base = []
        for o in before:
            if ChangeService.was_accepted(o):
                if not supp and getattr(o, "kind", None) != "supplement":
                    base = [o]            # the last accepted total
                break
            if (getattr(o, "kind", None) == "supplement") == supp:
                base.append(o)
        total = float(offer.total_one_time or 0)
        annual = ChangeService.annual_effect(offer)
        out = {"version": offer.version, "total": total}
        if base:
            top = max(base, key=lambda o: (float(o.total_one_time or 0), o.version))
            if total < float(top.total_one_time or 0) - 0.005:
                return {**out, "prev_version": top.version,
                        "prev_total": float(top.total_one_time or 0)}
            yearly = [(a, o) for o in base
                      if (a := ChangeService.annual_effect(o)) is not None]
            if yearly:
                a_top, a_o = max(yearly, key=lambda x: (x[0], x[1].version))
                if (annual or 0.0) < a_top - 0.005:
                    return {**out, "prev_version": a_o.version,
                            "prev_total": float(a_o.total_one_time or 0),
                            "annual": annual or 0.0, "prev_annual": a_top}
            return None
        if supp and total < -0.005:
            return out
        if supp and annual is not None and annual < -0.005:
            return {**out, "annual": annual}
        return None

    @staticmethod
    def drop_text(drop: dict, *, supplement: bool = False) -> str:
        """The refusal and changelog words for a drop (drop_against)."""
        what = f"Supplement v{drop['version']}" if supplement else f"v{drop['version']}"
        if "annual" in drop:
            return (f"{what} lowers the piece price effect to "
                    f"{drop['annual']:.2f}/yr"
                    + (f" (v{drop['prev_version']}: {drop['prev_annual']:.2f}/yr)"
                       if drop.get("prev_version") else ""))
        if drop.get("prev_version"):
            return (f"{what} at {drop['total']:.2f} is below "
                    f"v{drop['prev_version']} at {drop['prev_total']:.2f}")
        return f"{what} lowers the accepted total by {-drop['total']:.2f}"

    @staticmethod
    async def _ask_resign(session: AsyncSession, change: ChangeRequest, offer,
                          actor_id: int) -> None:
        """C14 (spec §7 "Next accept: PM re-signs"): once the customer
        accepted a newer offer or supplement, whoever signed an older one is
        told once to sign this one (the task row appears now, too)."""
        sides, latest = await ChangeService.signoff_sides_missing(session, change)
        what = "supplement" if getattr(offer, "kind", None) == "supplement" else "offer"
        names = {"pm": "PM", "quality": "Quality"}
        from app.services.notification_service import NotificationService
        if change.status == "quoted" or change.start_at_risk_approved_at is not None:
            # A6-02 (spec §0 decision needed): a first sign-off owed now
            # tells the side's members once (a re-sign: below)
            from app.services.decision_notices import sign_off_owed
            await sign_off_owed(session, change, sides, latest, actor_id)
        for side in sides:
            by = change.pm_signed_by if side == "pm" else change.quality_signed_by
            if by is None or by == actor_id or latest is None:
                continue
            await NotificationService.notify_once(
                session, [by], kind="task_new",
                subject_key=f"resign:{latest.id}:{side}",
                title=f"Sign again for {what} v{latest.version}: {change.change_number}"[:255],
                body=f"The customer accepted {what} v{latest.version}; your "
                     f"{names[side]} sign-off was on an earlier version.",
                link=f"/changes/{change.id}?tab=overview")

    @staticmethod
    async def supplement_drop_state(session: AsyncSession, change: ChangeRequest,
                                    offer) -> Optional[dict]:
        """§7 [R4] on a supplement: below the highest supplement sent since
        the last accepted version, or, with none, negative (drop_against)."""
        from app.models.change_offer import ChangeOffer
        rows = (await session.execute(
            select(ChangeOffer).where(ChangeOffer.change_id == change.id))).scalars().all()
        return ChangeService.drop_against(rows, offer)

    @staticmethod
    async def _record_supplement_answer(
        session: AsyncSession, change: ChangeRequest, offer, response: str,
        user_id: int, answer: dict,
    ) -> ChangeRequest:
        """The customer's answer to a supplement (spec §6-§7): accepted
        closes the open price (unless a lower total waits for its OK);
        still talking names the next contact; declined leaves the price
        open: Absorb (HARD #9's exit) or the run team puts the change on
        hold. The change keeps its status and its first acceptance."""
        now = datetime.utcnow()
        if response == "negotiating":
            from datetime import date as _date
            from app.utils.clock import business_today
            nxt = answer.get("next_contact")
            if isinstance(nxt, str) and nxt:
                nxt = _date.fromisoformat(nxt[:10])
            if isinstance(nxt, datetime):
                nxt = nxt.date()
            if nxt is None:
                from app.services.due_rules import CUSTOMER_CONTACT_WD, add_wd
                nxt = add_wd(now, CUSTOMER_CONTACT_WD).date()
            if nxt < business_today():
                raise ChangeError("The next contact date is in the past")
            change.customer_next_contact = nxt
            await session.flush()
            await ChangeService.append_changelog(
                session, change, "supplement_response_recorded",
                f"Supplement v{offer.version}: still talking, next contact "
                f"{nxt.isoformat()}", user_id,
                notes=(answer.get("note") or "").strip() or None)
            return change
        if response == "declined":
            evidence = await ChangeService._answer_evidence(
                session, change, {**answer, "ref_is_po": False},
                "The customer's reference for the decline (a filed mail or its "
                "reference)", "Mail 14 Oct from the buyer", user_id=user_id)
            offer.status = "declined"
            offer.accept_evidence = evidence
            offer.answered_at, offer.answered_by = now, user_id
            change.customer_next_contact = None
            await ChangeService.open_price(
                session, change, f"Supplement v{offer.version} declined: the price "
                "stays open (Absorb or hold)", user_id)
            await session.flush()
            from app.services.scope_change_service import ScopeChangeService
            await ScopeChangeService.on_customer_answer(session, change, offer, False, user_id)
            await ChangeService.append_changelog(
                session, change, "supplement_declined",
                f"Supplement v{offer.version} declined by the customer "
                f"({evidence['ref']}): Absorb, or the run team puts the change "
                "on hold", user_id, notes=evidence["ref"],
                new_value={"offer_id": offer.id, "version": offer.version})
            from app.services.notification_service import NotificationService
            await NotificationService.notify_once(
                session, [i for i in (change.lead_id, change.sales_owner_id)
                          if i is not None and i != user_id],
                kind="decision_needed", subject_key=f"supplement_declined:{offer.id}",
                title=f"Supplement v{offer.version} declined: absorb or hold: "
                      f"{change.change_number}"[:255],
                body=evidence["ref"], link=f"/changes/{change.id}?tab=offer")
            return change
        if response != "accepted":
            raise ChangeError(f"Invalid customer response '{response}'")
        evidence = await ChangeService._answer_evidence(
            session, change, answer,
            "The evidence of the customer's yes (the PO or mail filed on the "
            "change, or the PO number)", user_id=user_id)
        match = answer.get("po_match")
        if match not in ("yes", "no"):
            raise ChangeError(
                f"Say whether the PO matches supplement v{offer.version} exactly "
                "(yes / no)")
        differs = (answer.get("differs") or "").strip()
        if match == "no" and len(differs) < 5:
            raise ChangeError(
                "The PO differs: name the parts that differ and any other P/Ns on it")
        if not answer.get("confirm_total"):
            raise ChangeError(
                f"Confirm the customer says yes to v{offer.version} at its total "
                "(confirm_total)")
        evidence.update(po_match=match, differs=differs or None,
                        total=offer.total_one_time, version=offer.version)
        # §7 [R4] price diff: the accepted total (offer plus supplements)
        # against the last version sent before it: a negative supplement, or
        # one below the supplement it revised
        drop = await ChangeService.supplement_drop_state(session, change, offer)
        if drop is not None:
            from app.services.cm_rules import PRICE_DROP_REASONS, override_note_refusal
            why = override_note_refusal(
                answer.get("price_drop_code"), answer.get("price_drop_note"),
                codes=PRICE_DROP_REASONS)
            if why:
                raise ChangeError(
                    f"{ChangeService.drop_text(drop, supplement=True)}: say why ({why})")
            evidence["price_drop"] = drop
        offer.status = "accepted"
        offer.accept_evidence = evidence
        offer.answered_at, offer.answered_by = now, user_id
        change.customer_next_contact = None
        await session.flush()
        from app.services.scope_change_service import ScopeChangeService
        await ScopeChangeService.on_customer_answer(session, change, offer, True, user_id)
        await ChangeService.append_changelog(
            session, change, "supplement_accepted",
            f"Supplement v{offer.version} accepted by the customer ({evidence['ref']})",
            user_id, notes=differs or None,
            new_value={"offer_id": offer.id, "version": offer.version})
        if drop is not None:
            # the open price stays until PM / Management OK the lower total
            await ChangeService.open_price(
                session, change, f"Supplement v{offer.version} accepted at a lower "
                "total: the price stays open until the OK", user_id)
            await ChangeService._ask_price_drop_ok(
                session, change, drop, answer["price_drop_code"],
                answer["price_drop_note"].strip(), user_id, to_status="closed")
        elif change.price_open:
            await ChangeService._close_price(
                session, change, offer.id,
                f"Open price closed: the customer accepted supplement v{offer.version}",
                user_id)
        if match == "no":
            await ChangeService._on_po_differs(session, change, offer, evidence, user_id)
        # A4-02: the signatures follow the customer's yes, not the send
        from app.services.offer_service import OfferService
        await OfferService._withdraw_stale_signatures(
            session, change, offer, user_id, event="accepted")
        await ChangeService._ask_resign(session, change, offer, user_id)
        return change

    @staticmethod
    async def _on_po_differs(session: AsyncSession, change: ChangeRequest, offer,
                             evidence: dict, user_id: int) -> None:
        """The PO differs from the offer (spec §7): it opens a scope change
        card (type 'po_differs', the lead decides it); the lead and the Sales
        owner are told what differs."""
        from app.services import cm_switches
        carded = False
        if cm_switches.on("COMMERCIAL_V2") and change.status in (
                "quoted", "approved", "in_implementation", "in_validation"):
            from app.services.scope_change_service import ScopeChangeService
            actor = await session.get(User, user_id)
            await ScopeChangeService.request(
                session, change, actor, kind="po_differs", system=True,
                what=f"PO differs from v{offer.version}: {evidence.get('differs')}",
                ref=evidence.get("ref"))
            carded = True
        from app.services.notification_service import NotificationService
        # R33 one notice per event: the card already told the lead
        people = [i for i in (change.lead_id, change.sales_owner_id)
                  if i is not None and i != user_id
                  and not (carded and i == change.lead_id)]
        await NotificationService.notify_once(
            session, people, kind="po_differs",
            subject_key=f"po_differs:{offer.id}",
            title=f"PO differs from offer v{offer.version}: {change.change_number}"[:255],
            body=evidence.get("differs"), link=f"/changes/{change.id}?tab=offer")

    @staticmethod
    async def _pm_signoff_brief(session: AsyncSession, change: ChangeRequest,
                                latest, *, prev=None, prev_known: bool = False,
                                sent: Optional[list] = None) -> dict:
        """What the PM signs (spec §7 [R3]): the offer total, its margin
        and the margin delta against the version sent before it (both on
        the internal cost the latest version went out on), and the
        unconfirmed Assumed answers. A supplement is a delta, not a total
        (R37): the row shows it with the accepted total after it (offer plus
        accepted supplements plus this one) and no margin. A version sent
        before the internal cost was frozen shows its total only (R34: no
        costing summation per row). PM reads prices; Quality's row never
        carries them. My Tasks passes the versions it batched."""
        assumed = sum(1 for q in change.concerns
                      if q.answer_kind == "assumed" and q.confirmed_at is None
                      and q.retracted_at is None)
        out: dict = {"assumed_open": assumed}
        if latest is None or latest.total_one_time is None:
            return out
        from app.models.change_offer import ChangeOffer
        from app.services.offer_service import SEND_KEY
        if sent is None:
            sent = list((await session.execute(
                select(ChangeOffer).where(
                    ChangeOffer.change_id == change.id,
                    ChangeOffer.sent_at.isnot(None))
                .order_by(ChangeOffer.version))).scalars().all())
        if not prev_known:
            prev = next((o for o in reversed(sent) if o.version < latest.version), None)
        out.update(offer_total=float(latest.total_one_time),
                   offer_currency=latest.currency, margin_pct=None)
        if getattr(latest, "kind", None) == "supplement":
            before = sum(float(o.total_one_time or 0) for o in sent
                         if o.status == "accepted" and o.id != latest.id)
            out.update(supplement=True,
                       accepted_total=round(before + float(latest.total_one_time), 2))
            return out
        frozen = ((latest.data or {}).get(SEND_KEY) or {}).get("internal_cost")
        if frozen is None:
            return out

        def margin(total, internal):
            total = float(total or 0)
            return round((total - internal) / total * 100.0, 1) if total > 0 else None

        out["margin_pct"] = margin(latest.total_one_time, float(frozen))
        if (prev is not None and prev.total_one_time is not None
                and getattr(prev, "kind", None) != "supplement"):
            m_prev = margin(prev.total_one_time, float(frozen))
            out.update(prev_version=prev.version,
                       margin_delta_pts=(round(out["margin_pct"] - m_prev, 1)
                                         if out["margin_pct"] is not None
                                         and m_prev is not None else None))
        return out

    @staticmethod
    async def _ask_price_drop_ok(session: AsyncSession, change: ChangeRequest,
                                 drop: dict, code: str, note: str,
                                 user_id: int, *, to_status: str = "approved") -> None:
        """The OK of the lower total is an override of `price_drop` on the
        approval (decided by Project Management or Management, never the
        asker); the deciders are told once. `to_status` 'closed': the change
        is approved already (a supplement, a start at risk): the OK closes
        the open price instead (decide_transition_deviation)."""
        from app.services.cm_rules import PRICE_DROP_RULE, rule_label
        await ChangeService._load_deviations(session, change)
        if any(d.guard_key == PRICE_DROP_RULE and d.status == "pending"
               for d in change.transition_deviations):
            return
        dev = ChangeTransitionDeviation(
            change_id=change.id, to_status=to_status, reason=note,
            proposed_by=user_id, guard_key=PRICE_DROP_RULE,
            guard_reason=rule_label(PRICE_DROP_RULE), reason_code=code)
        session.add(dev)
        await session.flush()
        change.transition_deviations.append(dev)
        await ChangeService.append_changelog(
            session, change, "price_drop_asked",
            f"Accepted v{drop['version']} below "
            + (f"v{drop['prev_version']}" if drop.get("prev_version") else "the accepted total")
            + f": OK asked ({code})", user_id, field_name="deviation",
            new_value={"deviation_id": dev.id, "guard_key": PRICE_DROP_RULE,
                       "reason_code": code}, notes=note)
        await ChangeService._notify_override_deciders(session, change, dev, user_id)

    @staticmethod
    async def try_auto_approve(session: AsyncSession, change: ChangeRequest,
                               user_id: int) -> bool:
        """Spec §7 (COMMERCIAL_V2): approval is automatic once HARD #4 holds
        (the customer accepted the current offer, PM and Quality signed it)
        and no soft rule holds the hop (an open scope change, a price drop
        waiting for its OK). Logged as the system's step on the actor's
        last act; False when anything still holds."""
        from app.services import cm_switches
        if (not cm_switches.on("COMMERCIAL_V2") or change.status != "quoted"
                or not change.customer_relevant
                or change.customer_response != "accepted"):
            return False
        if not cm_switches.signatures_complete(change):
            return False
        if await ChangeService.solid_hard_refusal(session, change, "approved"):
            return False
        # a soft rule an approved override covers (a price drop OK'd) lets it go
        _, uncovered = await ChangeService.override_cover(session, change, "approved")
        if uncovered:
            return False
        await ChangeService.transition(
            session, change, "approved", user_id,
            reason="Approved automatically: the customer accepted the offer "
                   "and PM and Quality signed it")
        return True

    #: Where a PM / Quality signature may be given (COMMERCIAL_V2): the
    #: quote (HARD #4) through validation (HARD #9 at release).
    SIGNABLE_STATUSES = ("quoted", "approved", "in_implementation", "in_validation")

    @staticmethod
    async def sign_off(
        session: AsyncSession, change: ChangeRequest, role: str, user_id: int,
    ) -> ChangeRequest:
        if role not in SIGN_OFF_ROLES:
            raise ChangeError(f"Invalid sign-off role '{role}'")
        # R25/R37: a signature is given from the quote on until release,
        # never on a change still being scoped or one already done.
        from app.services import cm_switches
        if (cm_switches.on("COMMERCIAL_V2")
                and change.status not in ChangeService.SIGNABLE_STATUSES):
            raise ChangeError(
                "A sign-off is given from 'quoted' until release; this change "
                f"is '{change.status}'")
        other = change.quality_signed_by if role == "pm" else change.pm_signed_by
        if other is not None and other == user_id:
            raise ChangeError("PM and Quality sign-off must be different users")
        now = datetime.utcnow()
        # HARD #9: a signature is given on an offer (the latest one sent),
        # and release checks it is still the latest (C14 binds it further).
        latest = await ChangeService.signoff_offer(session, change)
        offer_id = latest.id if latest is not None else None
        if role == "pm":
            change.pm_signed_by, change.pm_signed_at = user_id, now
            change.pm_signed_offer_id = offer_id
        else:
            change.quality_signed_by, change.quality_signed_at = user_id, now
            change.quality_signed_offer_id = offer_id
        await session.flush()
        await ChangeService.append_changelog(
            session, change, "signed_off", f"{role} sign-off"
            + (f" for v{latest.version}" if latest is not None else ""), user_id,
            field_name=f"{role}_signed_by", new_value=user_id,
        )
        await ChangeService.try_auto_approve(session, change, user_id)
        return change

    @staticmethod
    async def internal_approval_outgrown(session: AsyncSession,
                                         change: ChangeRequest) -> bool:
        """HARD #8 holds for the amount approved: in costing after the
        internal approval, a total above the approved snapshot (a reopened
        costing, a raised estimate, a new position) needs the approver
        again (spec §5, R7). After approved, a quote above an estimate runs
        through price_open instead (C25)."""
        from app.services import cm_switches
        if (change.customer_relevant or change.status != "costing"
                or change.internal_approved_at is None
                or change.internal_approved_amount is None
                or not cm_switches.on("ASSESSMENT_V2")):
            return False
        from app.services.cost_service import CostService
        total = (await CostService.summation(session, change))["totals"]["grand_total"]
        return float(total or 0) > float(change.internal_approved_amount) + 0.005

    @staticmethod
    async def internal_approval_hold(session: AsyncSession,
                                     change: ChangeRequest) -> Optional[str]:
        """C5 (spec §5) on the internal approval: why the approver cannot
        approve yet (costing not finalized, no approved override of that
        rule), or None. One rule for POST .../internal-approval and the
        card's served hold (A3-09, R24)."""
        from app.services import cm_switches
        if change.status != "costing" or not cm_switches.on("ASSESSMENT_V2"):
            return None
        text = await ChangeService.costing_not_finalized_text(session, change)
        if not text:
            return None
        await ChangeService._load_deviations(session, change)
        if any(d.to_status == "approved" and d.status == "approved"
               and d.guard_key in ("costing_not_finalized", None)
               for d in change.transition_deviations):
            return None
        return (f"{text}. Approve once they are finalized, or with an "
                "approved override of 'Costing not finalized'")

    @staticmethod
    async def internal_above_over(session: AsyncSession,
                                  change: ChangeRequest) -> Optional[float]:
        """A3-05 (spec §4 [R4]): an internal change in costing whose open
        price comes from quotes above the approved estimate: the amount
        over it (the approver re-approves the new total, or it is
        absorbed). None when there is nothing to re-approve."""
        from app.services import cm_switches
        if (change.customer_relevant or change.status != "costing"
                or not change.price_open or not cm_switches.on("ASSESSMENT_V2")):
            return None
        from app.models.change_cost import CostingPosition
        above = (await session.execute(
            select(CostingPosition).where(
                CostingPosition.change_id == change.id,
                CostingPosition.estimate_check == "above"))).scalars().all()
        if not above:
            return None
        # the amount over counts where the line still reads its estimate; a
        # line moved to its quote carries it in the total already
        return float(sum(p.estimate_over or 0 for p in above if p.estimated))

    @staticmethod
    async def internal_reapproval_owed(session: AsyncSession,
                                       change: ChangeRequest) -> bool:
        """The internal approval given is owed again: the total outgrew it,
        or a quote came in above its estimate (A3-05)."""
        return (await ChangeService.internal_approval_outgrown(session, change)
                or (change.internal_approved_at is not None
                    and await ChangeService.internal_above_over(session, change)
                    is not None))

    @staticmethod
    async def withdraw_outgrown_internal_approval(
            session: AsyncSession, change: ChangeRequest, actor_id: Optional[int]) -> bool:
        """A costing finalized above the approved total withdraws the
        internal approval: the approver's card and task come back by
        themselves (one notice per withdrawn approval, no amount in it:
        an approver may lack price view)."""
        if not await ChangeService.internal_approval_outgrown(session, change):
            return False
        old_at, old_amount = change.internal_approved_at, change.internal_approved_amount
        change.internal_approved_at = None
        change.internal_approved_by = None
        change.internal_approved_amount = None
        await session.flush()
        await ChangeService.append_changelog(
            session, change, "internal_approval_withdrawn",
            "Internal approval withdrawn: costs rose after it; the approver "
            "approves the new total", actor_id,
            field_name="internal_approved_amount", old_value=old_amount)
        from app.services.notification_service import NotificationService
        ids = await ChangeService.internal_approver_ids(session, change)
        await NotificationService.notify_once(
            session, [i for i in ids if i != actor_id], kind="task_new",
            subject_key=f"internal_reapprove:{change.id}:{int(old_at.timestamp())}",
            title=f"Costs rose after your approval: approve again: "
                  f"{change.change_number}"[:255],
            body="Costs rose above the approved total.",
            link=f"/changes/{change.id}?tab=costing")
        return True

    @staticmethod
    async def approve_internal_costs(
        session: AsyncSession, change: ChangeRequest, actor: User,
        *, note: Optional[str] = None,
        release_due_date: Optional[datetime] = None,
        release_due_reason: Optional[str] = None,
        rationale: Optional[str] = None, volume: Optional[float] = None,
        saving: Optional[float] = None, saving_basis: Optional[str] = None,
    ) -> ChangeRequest:
        """Internal costing branch: PM approves the summation total instead of
        a customer quote. Amount is snapshotted for the later P&L view.
        Authorization (admin or Project Manager department member) is
        enforced by the caller via user_can_approve_internal_costs — see
        POST /{id}/internal-approval in changes.py."""
        if change.customer_relevant:
            raise ChangeError(
                "Customer-relevant changes are approved via the customer quote")
        # 'costing' is the normal branch; 'quoted' is tolerated for legacy internal
        # changes that were driven through the quote status before the costing-path
        # split existed — they still need an internal cost approval to reach approved.
        if change.status not in ("costing", "quoted"):
            raise ChangeError("Internal cost approval happens in 'costing' or 'quoted'")
        if (change.internal_approved_at is not None
                and not await ChangeService.internal_reapproval_owed(session, change)):
            raise ChangeError("Internal costs are already approved")
        # A3-05: re-approving a quote above the estimate approves the total
        # with the amount over it (the position still reads its estimate)
        over = await ChangeService.internal_above_over(session, change)
        # HARD #8: never the raiser, whoever calls this.
        if change.raised_by == actor.id:
            raise ChangeError(
                "The raiser does not approve their own change's spend: an "
                "engineering approver does (4-eyes)")
        # C5 (spec §5): approval waits for every department's finalized
        # costing; an approved override of that rule lets it go ahead.
        from app.services import cm_switches
        hold = await ChangeService.internal_approval_hold(session, change)
        if hold:
            raise ChangeError(hold)
        # Internal path has no quote step, so approval is where deadline #2
        # is born — mirror of the acceptance rule for customer changes.
        if release_due_date is None and change.release_due_date is None:
            raise ChangeError(
                "Internal approval requires a release deadline (release_due_date)")
        from app.services.cost_service import CostService
        summ = await CostService.summation(session, change)
        if cm_switches.on("ASSESSMENT_V2"):
            # Spec §5: the approval card. Always why (rationale pick); with
            # money, the volume and the yearly saving it runs on, and whether
            # that saving is calculated or estimated (payback is computed).
            # All at no cost: one click + the rationale.
            # Every missing part of the case in one refusal (one round trip).
            from app.models.change import INTERNAL_RATIONALES, SAVING_BASES
            missing = []
            if rationale not in INTERNAL_RATIONALES:
                missing.append("why we spend it (" + ", ".join(INTERNAL_RATIONALES) + ")")
            if abs(float(summ["totals"]["grand_total"] or 0)) > 0.004:
                if not (volume and volume > 0):
                    missing.append("the annual volume the saving runs on (pieces per year)")
                if saving is None or saving < 0:
                    missing.append("the saving per year (0 when there is none, e.g. "
                                   "a quality change)")
                if saving_basis not in SAVING_BASES:
                    missing.append("whether the saving is calculated or an estimate")
            if missing:
                raise ChangeError("Say " + "; ".join(missing))
            change.internal_rationale = rationale
            change.internal_volume = volume
            change.internal_saving = saving
            change.internal_saving_basis = saving_basis if saving is not None else None
        change.internal_approved_by = actor.id
        change.internal_approved_at = datetime.utcnow()
        change.internal_approved_amount = (summ["totals"]["grand_total"] or 0) + (over or 0)
        change.internal_approval_note = note
        if release_due_date is not None:
            await ChangeService._apply_release_deadline(
                session, change, release_due_date, release_due_reason, actor.id)
        await session.flush()
        await ChangeService.append_changelog(
            session, change, "internal_costs_approved",
            f"Internal costs approved ({change.internal_approved_amount:.2f}"
            + (f", incl. {over:.2f} above the estimate" if over else "") + ")",
            actor.id, field_name="internal_approved_amount",
            new_value=change.internal_approved_amount, notes=note)
        # A3-05 (spec §4 [R4]): a quote above the approved estimate is
        # answered by re-approving (or absorbing); the re-approval of the
        # new total clears the open price the 'above' checks caused. A price
        # open for another cause (start at risk, an open scope change card)
        # stays open.
        if over is not None:
            from app.services.cm_rules import ABSORB_RULE
            from app.services import scope_change_service as _scs
            if (change.start_at_risk_approved_at is None
                    and not await _scs.open_cards(session, change)):
                change.price_open = False
                await ChangeService._settle_estimate_checks(session, change)
                for d in change.transition_deviations:
                    if d.guard_key == ABSORB_RULE and d.status == "pending":
                        d.status = "withdrawn"      # nothing left to absorb
                await session.flush()
                await ChangeService.append_changelog(
                    session, change, "price_closed",
                    "Price no longer open: the approver re-approved the new total",
                    actor.id, field_name="price_open", old_value=True, new_value=False)
        # The internal branch has no offer to freeze the plan into: the
        # planned P&L is frozen here, append-only, as its own changelog row
        # (price-redacted via the "pnl" key); PnlService reads it as the
        # planned basis (spec §16 follow-up).
        from app.services.pnl_service import PnlService
        pnl = await PnlService.planned_figures(session, change, None)
        await ChangeService.append_changelog(
            session, change, "pnl_frozen",
            "Planned P&L frozen at internal approval", actor.id,
            new_value={"pnl": pnl})
        # N2: the lead's next step (record the approval) is told
        if change.lead_id is not None and change.lead_id != actor.id:
            from app.services.notification_service import NotificationService
            await NotificationService.notify_once(
                session, [change.lead_id], kind="task_new",
                subject_key=f"chg:{change.id}:internal_approved:"
                            f"{change.internal_approved_amount:.2f}",
                title=f"Costs approved: {change.change_number}: record the approval"[:255],
                body=(f"'{change.title}': internal costs approved "
                      f"({change.internal_approved_amount:.2f}). Move it to approved."),
                link=f"/changes/{change.id}?tab=overview")
        return change

    @staticmethod
    async def add_attachment(
        session: AsyncSession, change: ChangeRequest, *, filename: str,
        stored_path: str, content_type: str, size_bytes: int, sha256: str, user_id: int,
        kind: str = "general", responds_to_id: Optional[int] = None,
        concern_id: Optional[int] = None, assessment_id: Optional[int] = None,
        costing_offer_id: Optional[int] = None,
        actor: Optional[User] = None,
        validation_issue_id: Optional[int] = None,
        case_ref: Optional[str] = None,
        reused_from: Optional[ChangeAttachment] = None,
    ) -> ChangeAttachment:
        # Documents uploaded during capture/scoping are the baseline a decision
        # is made on; later ones are tracked separately as post_scoping changes.
        phase = "baseline" if change.status in SCOPING_STATUSES else "post_scoping"
        if kind not in ATTACHMENT_KINDS:
            raise ChangeError(f"Invalid attachment kind '{kind}'")
        # The documents a checklist row owes take only the file types they
        # come in (the change presentation: PowerPoint or its PDF export).
        # A document picked from the change itself (Christoph 2026-11-17: the
        # customer's request or a deck another department already made) is
        # taken as it is, e.g. the request mail (.msg).
        exts = None if reused_from is not None else checklist.allowed_extensions(kind)
        if exts and not filename.lower().endswith(exts):
            raise ChangeError(
                f"{checklist.DOCUMENT_PHRASES[kind].capitalize()} must be a "
                f"{', '.join(exts)} file (got '{filename}')")
        # Customer correspondence belongs to the change, not to one department's
        # assessment or one open question. Filing it into a container would hide
        # it from everyone who is not looking in that container — the opposite
        # of why it is kept.
        if kind == "customer_email" and (assessment_id is not None
                                         or concern_id is not None
                                         or costing_offer_id is not None):
            raise ChangeError(
                "Customer correspondence is filed on the change itself, not "
                "into an assessment or a concern")
        # A vendor quote is the document its offer IS: it has no meaning loose
        # on the change (which offer?) and none in another container. So the
        # link is required in one direction and exclusive in the other.
        if kind == "vendor_quote" and costing_offer_id is None:
            raise ChangeError(
                "A vendor quote must name the costing offer it belongs to")
        if costing_offer_id is not None and kind != "vendor_quote":
            raise ChangeError(
                "Only a vendor_quote is filed against a costing offer")
        # Only an answer may point at a question, and only at a real question
        # on THIS change — a dangling or cross-change link would make the
        # needs-info loop unreadable, which is the whole point of the field.
        if responds_to_id is not None:
            if kind != "info_response":
                raise ChangeError(
                    "Only an info_response may name the attachment it answers")
            target = await session.get(ChangeAttachment, responds_to_id)
            if target is None or target.change_id != change.id:
                raise ChangeError(
                    f"Attachment {responds_to_id} not found on this change")
            if target.kind != "info_request":
                raise ChangeError("An info_response must answer an info_request")
        # A concern is a container only while it is open: filing a document
        # into a settled question would rewrite a closed exchange. Anyone may
        # add to an open one — the asker explains, Sales answers.
        if concern_id is not None:
            concern = await session.get(ChangeConcern, concern_id)
            if concern is None or concern.change_id != change.id:
                raise ChangeError(f"Concern {concern_id} not found on this change")
            if not concern.is_open:
                raise ChangeError(
                    "That concern is already settled — attach to the change "
                    "instead")
        # A document belongs to ONE container: filing it into both a question
        # and an assessment would make "where does this live" unanswerable.
        # A validation issue (spec §12) is the fourth container: its
        # evidence and the customer's mails about it (general or
        # customer_email), filed by whoever works on the issue.
        if validation_issue_id is not None:
            from app.services.validation_issue_service import ValidationIssueService
            await ValidationIssueService.check_attach(
                session, change, validation_issue_id, kind, actor)
        if sum(1 for c in (concern_id, assessment_id, costing_offer_id,
                           validation_issue_id)
               if c is not None) > 1:
            raise ChangeError(
                "An attachment belongs to a concern, an assessment or a "
                "costing offer — not to more than one")
        if assessment_id is not None:
            a = await session.get(ChangeAssessment, assessment_id)
            if a is None or a.change_id != change.id:
                raise ChangeError(
                    f"Assessment {assessment_id} not found on this change")
            # Evidence is the department's own claim, so the department (or
            # whoever is accountable for the change) files it.
            if actor is not None and not await ChangeService._may_attach_evidence(
                    session, change, a, actor):
                raise ChangeError(
                    "Only a member of the assessed department, the change "
                    "lead, Project Management, Sales or an admin may attach "
                    "evidence to that assessment")
        if costing_offer_id is not None:
            from app.services.costing_position_service import (
                CostingPositionError, CostingPositionService,
            )
            try:
                offer = await CostingPositionService.get_offer(
                    session, change, costing_offer_id)
            except CostingPositionError as e:
                raise ChangeError(str(e))
            # Whoever may write the position may document its offers: the
            # quote and the number it justifies are one act.
            position = await session.get(CostingPosition, offer.position_id)
            if actor is not None and not await CostingPositionService.may_write(
                    session, change, position.department_id, actor):
                raise ChangeError(
                    "Only a member of the costing department, Project "
                    "Management or an admin may attach a quote to that offer")
        att = ChangeAttachment(
            change_id=change.id, filename=filename, stored_path=stored_path,
            content_type=content_type, size_bytes=size_bytes, sha256=sha256,
            uploaded_by=user_id, phase=phase, kind=kind,
            responds_to_id=responds_to_id, concern_id=concern_id,
            assessment_id=assessment_id, costing_offer_id=costing_offer_id,
            validation_issue_id=validation_issue_id,
            case_ref=case_ref if assessment_id is not None else None,
        )
        session.add(att)
        await session.flush()
        if kind == "vendor_quote" and costing_offer_id is not None:
            # Christoph 2026-11-08: the shop's wait closes when its quote is
            # in WITH the file, not when a price is typed
            from app.models.change_cost import CostingOffer as _Offer, CostingPosition as _Pos
            from app.services import supplier_wait_service as _sw
            offer = await session.get(_Offer, costing_offer_id)
            pos = await session.get(_Pos, offer.position_id) if offer else None
            if offer is not None and pos is not None:
                for w in await _sw.open_waits(session, [change.id], "costing"):
                    if (w.department_id == pos.department_id
                            and w.vendor_name.strip().lower() == offer.vendor_name.strip().lower()
                            and w.position_id in (None, pos.id)):
                        w.closed_at = datetime.utcnow()
                        w.closed_by = user_id
                        w.close_reason = "received"
                await session.flush()
        await ChangeService.append_changelog(
            session, change, "attachment_added",
            (f"Reused {filename} from the change's documents as {kind}"
             if reused_from is not None
             else f"Attached {filename} ({phase}, {kind})"), user_id,
            new_value={"filename": filename, "phase": phase, "kind": kind,
                       "responds_to_id": responds_to_id,
                       "concern_id": concern_id,
                       "assessment_id": assessment_id,
                       "costing_offer_id": costing_offer_id,
                       "validation_issue_id": validation_issue_id,
                       **({"reused_from_id": reused_from.id}
                          if reused_from is not None else {})},
        )
        if validation_issue_id is not None and kind == "customer_email":
            # A6-02: the customer's mail on a requested concession makes it
            # Quality's decision (spec §10 "then Quality decides")
            from app.services.decision_notices import concession_owed
            from app.services.validation_issue_service import ValidationIssue
            issue = await session.get(ValidationIssue, validation_issue_id)
            if issue is not None:
                await concession_owed(session, change, issue, user_id)
        return att

    @staticmethod
    async def delete_attachment(
        session: AsyncSession, change: ChangeRequest, att: ChangeAttachment, user_id: int,
    ) -> str:
        """Remove an attachment row and log it. Returns the stored path so the
        caller (which owns filesystem access) can unlink the file."""
        filename = att.filename
        stored_path = att.stored_path
        await session.delete(att)
        await session.flush()
        # A file linked by reference (C9: the intake's customer files) is
        # the revision's own: never unlink a path somebody else still holds.
        from app.models.part import RevisionFile
        shared = (await session.execute(select(func.count()).select_from(RevisionFile)
                                        .where(RevisionFile.file_path == stored_path))).scalar() \
            or (await session.execute(select(func.count()).select_from(ChangeAttachment)
                                      .where(ChangeAttachment.stored_path == stored_path))).scalar()
        if shared:
            stored_path = None
        await ChangeService.append_changelog(
            session, change, "attachment_removed", f"Removed {filename}", user_id,
            # kind + offer so a vendor quote's removal can be redacted by the
            # same rule as its addition (price_redaction.QuoteReader)
            old_value={"filename": filename, "kind": att.kind,
                       "costing_offer_id": att.costing_offer_id},
        )
        return stored_path
