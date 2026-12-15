"""Early stages polish: capture, scoping, assessment (spec 2026-09-25 §16).

What lives here, and why in one module:
- transition rights for the early hops (P1-4), shared by the endpoint and
  the "stage state" payload so the buttons and the gate agree;
- impact-edit rights (P1-5), post-quote scope changes and the title that
  follows the lead item;
- the "stage state" payload the cockpit reads: who the assessment waits on,
  whether everything is in, not-feasible verdicts with their Change PPT,
  pending "not our responsibility" declines, the routing deviation's
  decider, end states and the Blocked by rows (P1-5 to P1-8, P2);
- the per-department checklist draft (P1-1);
- the change's own audit trail by entity ids (P1-9).

Every refusal text is plain English without dashes used as punctuation, so
it reads well in a toast.
"""
from __future__ import annotations

import json
from datetime import datetime
from typing import Optional

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.change import (
    BLOCKING_LETTERS, SCOPING_STATUSES, ChangeAssessment, ChangeChangelog,
    ChangeImpactedItem, ChangeRequest,
)
from app.models.entities import User
from app.models.part import Part
from app.models.workflow import Department
from app.services import cm_labels
from app.services.change_people import is_acting
from app.services.change_service import (
    ALLOWED_TRANSITIONS, IMPACT_LOCKED_STATUSES, ChangeError, ChangeService,
)

# Impact edits from here on no longer match the offer (spec §16).
POST_QUOTE_STATUSES = ("quoted", "approved")
# C16 (spec §4, ASSESSMENT_V2): after the lock and before the offer, an
# impact edit needs a reason too and reopens the affected departments.
LOCKED_PRE_QUOTE = ("in_assessment", "costing", "quoting")
# A3-06: where an impact-yes answer is sent back after an impact edit
# (quoting steps back to costing first; from quoted on the scope change runs)
SEND_BACK_STATUSES = ("in_assessment", "costing")
# The hops whose rights §16 P1-4 sets.
RUN_TEAM_TARGETS = ("rejected", "cancelled", "on_hold")
# ECR-solid C1 (switch COMMERCIAL_V2): the mid-flow hops are the run team's
# too. A random department member approving, starting implementation or
# validation, reopening a rejection or lifting a hold (often "no PO yet")
# would put the wrong name on the changelog. Every hop out of on_hold counts.
RUN_TEAM_MIDFLOW_HOPS = (
    ("quoted", "approved"), ("costing", "approved"),
    ("approved", "in_implementation"), ("in_implementation", "in_validation"),
    ("rejected", "scoping"),
)
TITLE_MAX_LENGTH = 255


def _v2() -> bool:
    from app.services import cm_switches
    return cm_switches.on("ASSESSMENT_V2")


class EarlyStageService:

    # ------------------------------------------------------------------
    # Who is who on this change
    # ------------------------------------------------------------------
    @staticmethod
    async def _roles(session: AsyncSession, change: ChangeRequest,
                     user: User) -> dict:
        """Acts-as aware: effective_role drops the admin bypass for an
        acting admin, and department membership is the effective one."""
        from app.services.meeting_service import MeetingService
        admin = user.effective_role == "admin"
        # Acting as a department is being exactly that department: the
        # personal lead privilege steps aside, like the admin bypass.
        from app.services.change_people import holds_lead
        lead = holds_lead(change, user)
        pm = await MeetingService.user_is_pm_member(session, user)
        sales = await EarlyStageService._member_of(session, user, "Sales")
        return {"admin": admin, "lead": lead, "pm": pm, "sales": sales,
                "run_team": admin or lead or pm}

    @staticmethod
    async def _member_of(session: AsyncSession, user: User, name: str) -> bool:
        """Membership without the admin shortcut ChangeService's helper has."""
        from app.services.workflow_service import WorkflowService
        dept_id = (await session.execute(
            select(Department.id).where(Department.name == name))).scalar_one_or_none()
        if dept_id is None:
            return False
        return dept_id in await WorkflowService.effective_department_ids(session, user)

    # ------------------------------------------------------------------
    # P1-4: transition rights
    # ------------------------------------------------------------------
    @staticmethod
    async def transition_refusal(session: AsyncSession, change: ChangeRequest,
                                 user: User, to_status: str) -> Optional[str]:
        """None when the user may attempt this hop, else the 403 text.

        - reject, cancel, hold, recall to scoping, close the assessment:
          the change lead, Project Management members, admin;
        - kick off (captured -> scoping) and reject at capture: the run
          team (Project Management captures, Christoph 2026-10-26,
          migration 152; Sales no longer does);
        - Sales may reject a quoted change the customer declined (the
          commercial answer is theirs);
        - ECR-solid C1 (switch COMMERCIAL_V2): approve, start implementation,
          start validation, reopen a rejection and every resume from hold
          are the run team's too (RUN_TEAM_MIDFLOW_HOPS).
        Only hops that exist are judged: an illegal one keeps its 400."""
        frm = change.status
        if to_status not in ALLOWED_TRANSITIONS.get(frm, set()):
            return None
        early_hop = (
            to_status in RUN_TEAM_TARGETS
            or (frm == "captured" and to_status == "scoping")
            or (frm == "in_assessment" and to_status in ("scoping", "costing")))
        from app.services import cm_switches
        midflow_hop = cm_switches.on("COMMERCIAL_V2") and (
            (frm, to_status) in RUN_TEAM_MIDFLOW_HOPS or frm == "on_hold")
        if not (early_hop or midflow_hop):
            return None
        r = await EarlyStageService._roles(session, change, user)
        if r["run_team"]:
            return None
        # Project Management captures (migration 152): the hand-over and a
        # rejection at capture are the run team's alone; Sales supplies the
        # customer's facts but no longer hands over.
        if frm == "quoted" and to_status == "rejected" and r["sales"]:
            return None
        if frm == "on_hold" and to_status != "cancelled":
            return ("Only the change lead, Project Management or an admin may "
                    "resume this change")
        verb = {
            "approved": "approve this change",
            "in_implementation": "start implementation",
            "in_validation": "start validation",
            "rejected": "reject this change",
            "cancelled": "cancel this change",
            "on_hold": "put this change on hold",
            "scoping": ("hand this change over to scoping" if frm == "captured"
                        else "reopen this change" if frm == "rejected"
                        else "recall this change to scoping"),
            "costing": "close the assessment",
        }.get(to_status, f"move this change to '{to_status}'")
        return f"Only the change lead, Project Management or an admin may {verb}"

    @staticmethod
    async def transition_rights(session: AsyncSession, change: ChangeRequest,
                                user: User) -> dict:
        """{to_status: bool} for every hop out of the current status: the
        early-stage rights above plus the endpoint's existing role gates, so
        a hidden button is a refused request and the other way round. A
        read-only user (a viewer named as lead too) takes no hop (R24: the
        auth layer refuses every write with 403)."""
        out = {}
        if user.effective_role == "viewer":
            return {t: False for t in sorted(ALLOWED_TRANSITIONS.get(change.status, set()))}
        for to_status in sorted(ALLOWED_TRANSITIONS.get(change.status, set())):
            ok = await EarlyStageService.may_take_hop(session, change, user, to_status)
            if ok and await EarlyStageService.hard_refusal(
                    session, change, to_status) is not None:
                ok = False
            out[to_status] = ok
        return out

    @staticmethod
    async def may_take_hop(session: AsyncSession, change: ChangeRequest,
                           user: User, to_status: str) -> bool:
        """The role side of a hop: the early-stage rights plus the
        endpoint's own role gates, without the HARD rules (transition_rights
        adds those)."""
        ok = await EarlyStageService.transition_refusal(
            session, change, user, to_status) is None
        if ok and (change.status, to_status) in ChangeService.QUOTE_STAGE_TRANSITIONS:
            ok = await ChangeService.user_can_run_quote_stage(
                session, user, change, to_status=to_status)
        if ok and (change.status, to_status) == ChangeService.COSTING_REOPEN:
            ok = await ChangeService.user_can_reopen_costing(session, user, change)
        if ok and change.status == "scoping" and to_status == "approved":
            # the mother plant's side track: the same right as the
            # endpoint (PM, the change lead, admin)
            from app.services.mother_plant_service import MotherPlantService
            ok = await MotherPlantService.may_send(session, change, user)
        if ok and change.status == "in_validation" and to_status == "in_implementation":
            from app.services.validation_service import ValidationService
            ok = await ValidationService.may_escalate(session, change, user)
        if ok and to_status in ("released", "closed"):
            from app.services.release_service import ReleaseService
            ok = await ReleaseService.is_pm_or_lead(session, change, user)
            if not ok and change.status == "rejected" and to_status == "closed":
                ok = await ChangeService._user_in_department(session, user, "Sales")
        return ok

    @staticmethod
    async def override_ask_refusal(session: AsyncSession, change: ChangeRequest,
                                   user: User, to_status: str) -> Optional[str]:
        """None when the user may ask for an override of what holds this
        hop: who may take the step, or the run team (lead, Project
        Management, admin). Anyone else would only notify whole departments
        (R33); the UI offers Override to the same people. 403 text."""
        if user.effective_role == "viewer":
            return "Read-only users cannot ask for an override"
        if (await EarlyStageService._roles(session, change, user))["run_team"]:
            return None
        # a step that does not leave this status is nobody's to take
        if (to_status in ALLOWED_TRANSITIONS.get(change.status, set())
                and await EarlyStageService.may_take_hop(
                    session, change, user, to_status)):
            return None
        return ("Only who may take this step, the change lead, Project "
                "Management or an admin may ask for an override")

    @staticmethod
    async def transition_blocks(session: AsyncSession,
                                change: ChangeRequest) -> dict:
        """{to_status: block} for every forward hop that would be refused
        today (final walk P2-5), so the cockpit disables its next step with
        the reason instead of offering a button that answers 400.

        block = {kind: 'hard' | 'gate' | 'guard' | 'decide', reason,
        gate_key, target_tab, deviation_possible, pending_deviation_id}.
        'hard' is a rule no deviation lifts; 'gate' a D1 gate not answered
        Yes (target tab 'd1'); 'decide' a rule with its own decision (the
        routing change), never overridden; 'guard' any other soft guard.
        A hop an approved deviation already covers is not blocked and not
        listed. Reject, cancel and hold
        are never listed: they are not the next step."""
        from app.models.change_cost import GATE_TARGET_STATUS
        out: dict = {}
        for to_status in sorted(ALLOWED_TRANSITIONS.get(change.status, set())):
            if to_status in RUN_TEAM_TARGETS:
                continue
            hard = await EarlyStageService.hard_refusal(session, change, to_status)
            if hard is not None:
                out[to_status] = {"kind": "hard", "reason": hard, "gate_key": None,
                                  "target_tab": None, "deviation_possible": False,
                                  "pending_deviation_id": None}
                continue
            from app.services import cm_switches
            devs = [d for d in change.transition_deviations if d.to_status == to_status]
            if cm_switches.on("COMMERCIAL_V2"):
                # C6: covered only when every holding rule has its override
                _, uncovered = await ChangeService.override_cover(
                    session, change, to_status)
                if not uncovered:
                    continue
                from app.services.cm_rules import DECIDE_ONLY_RULES
                overridable = [r for r in uncovered if r.key not in DECIDE_ONLY_RULES]
                if not overridable:
                    # decided, not overridden (the routing change)
                    out[to_status] = {
                        "kind": "decide", "reason": uncovered[0],
                        "rule": uncovered[0].key, "gate_key": None,
                        "target_tab": "assessments", "deviation_possible": False,
                        "pending_deviation_id": None}
                    continue
                reason = overridable[0]
                pending = ChangeService.pending_override(change, to_status, reason.key)
            else:
                reason = await ChangeService._guard(session, change, to_status)
                if reason is None:
                    continue
                if any(d.status == "approved" for d in devs):
                    continue
                pending = next((d for d in devs if d.status == "pending"), None)
            gate = next((g for g in change.gates
                         if GATE_TARGET_STATUS.get(g.gate_key) == to_status
                         and g.decision != "yes"), None)
            is_gate = gate is not None and reason == ChangeService.gate_message(
                gate.gate_key, gate.decision)
            out[to_status] = {
                "kind": "gate" if is_gate else "guard",
                "reason": reason,
                "rule": getattr(reason, "key", None),
                "gate_key": gate.gate_key if is_gate else None,
                "target_tab": "d1" if is_gate else None,
                "deviation_possible": True,
                "pending_deviation_id": pending.id if pending else None,
            }
        return out

    @staticmethod
    async def hard_refusal(session: AsyncSession, change: ChangeRequest,
                           to_status: str) -> Optional[str]:
        """The HARD rules of ChangeService.transition that no deviation
        lifts, so a button is never offered for a hop that is certain to be
        refused (spec §16: e.g. scoping -> approved is the mother plant's
        side track only)."""
        from app.services import mother_plants as mp
        mother_plant = mp.is_mother_plant(change)
        if mother_plant and to_status in mp.MOTHER_PLANT_SKIPPED:
            return (f"A change from {mp.plant_name(change)} has no assessment, "
                    "costing or quote")
        from app.services.engineering_review_service import review_refusal
        refusal = review_refusal(change, to_status)
        if refusal is not None:
            return refusal
        if change.status == "scoping" and to_status == "approved":
            if not mother_plant:
                return (f"Only a change from {mp.FALLBACK_NAME} goes from "
                        "scoping to approved")
            from app.services.mother_plant_service import MotherPlantService
            return await MotherPlantService.approval_blocker(session, change)
        if to_status == "approved" and not mother_plant:
            if change.customer_relevant:
                if change.customer_response != "accepted":
                    return "Customer has not accepted the offer"
                from app.services import cm_switches
                if not cm_switches.signatures_complete(change):
                    return ("Both PM and Quality sign-off are required"
                            if cm_switches.QUALITY_SIGNOFF_REQUIRED
                            else "The PM sign-off is required")
                if change.status == "costing":
                    return "Customer-relevant changes must go through the quote"
            elif change.internal_approved_at is None:
                return "Internal cost approval is required before approval"
        if to_status in ("quoting", "quoted") and not change.customer_relevant:
            return "Internal changes skip the quote"
        if to_status == "in_assessment" and change.impact_confirmed_at is None:
            return "Impacted set is not locked"
        # ECR-solid HARD #3 and #9 (the same check transition() runs)
        hard = await ChangeService.solid_hard_refusal(session, change, to_status)
        if hard is not None:
            return hard
        if change.status == "on_hold" and to_status != "cancelled":
            before = await ChangeService._status_before_hold(session, change)
            if before is not None and before != "on_hold" and to_status != before:
                return f"Resume to '{before}'"
        return None

    # ------------------------------------------------------------------
    # P1-5: impact edits
    # ------------------------------------------------------------------
    @staticmethod
    async def impact_edit_refusal(session: AsyncSession, change: ChangeRequest,
                                  user: User) -> Optional[str]:
        """Editing the impacted set: the change lead, Project Management
        members, admin, at any open stage (after the lock their edit clears
        Development's confirmation: that is the reopen). Development, APQP,
        Manufacturing and Tool Engineer members (acts-as aware) pick the set
        themselves while it is at scoping and not locked (2026-10-28)."""
        r = await EarlyStageService._roles(session, change, user)
        if r["run_team"]:
            return None
        if (change.status == "scoping"
                and await ChangeService.user_can_pick_impact(session, user)):
            # Switch off (cm_switches): no manual lock to respect in scoping,
            # the set locks at the 'proceed' decision.
            if change.impact_confirmed_at is None or not change.impact_confirm_step:
                return None
            return ("The impacted set is locked (confirmed by Development). "
                    "Only the change lead, Project Management or an admin may "
                    "reopen it by editing")
        return ("Only Development, APQP, Manufacturing or Tool Engineer (at "
                "scoping, before the lock), the change lead, Project Management "
                "or an admin may edit the impacted items")

    @staticmethod
    def post_quote(change: ChangeRequest) -> bool:
        return change.status in POST_QUOTE_STATUSES

    @staticmethod
    async def _objects_by_department(session: AsyncSession,
                                     change: ChangeRequest) -> dict[int, set]:
        await session.refresh(change, ["impacted_items"])
        return {d["department_id"]: {o["id"] for o in d["objects"]}
                for d in await ChangeService.assessment_objects(session, change)}

    @staticmethod
    async def begin_impact_edit(session: AsyncSession, change: ChangeRequest,
                                reason: Optional[str]) -> Optional[dict]:
        """Before an impact edit. From 'quoted' on the edit needs a reason
        (the offer no longer covers the scope); returns the department ->
        objects snapshot the post-quote bookkeeping diffs against, or None
        when the edit is an ordinary pre-quote one."""
        from app.services import cm_switches
        if (change.status in LOCKED_PRE_QUOTE and cm_switches.on("ASSESSMENT_V2")):
            # C16: the departments assessed this set; a change of it says why
            if len((reason or "").strip()) < 5:
                raise ChangeError(
                    "The impacted set is locked and the departments assessed "
                    "it: say why it changes (reason required, 5+ characters)")
            return await EarlyStageService._objects_by_department(session, change)
        if not EarlyStageService.post_quote(change):
            return None
        if not (reason or "").strip():
            raise ChangeError(
                "The offer is already out: say why the impacted items change "
                "(reason required)")
        return await EarlyStageService._objects_by_department(session, change)

    @staticmethod
    async def finish_impact_edit(session: AsyncSession, change: ChangeRequest,
                                 user_id: int, reason: Optional[str],
                                 before: Optional[dict],
                                 part_ids: list[int]) -> None:
        """After an impact edit: recompose the title, and from 'quoted' on
        flag the scope change and reopen costing for the departments whose
        objects moved (all routed ones when nothing is traceable)."""
        await EarlyStageService.recompose_title(session, change, user_id)
        if before is None:
            return
        after = await EarlyStageService._objects_by_department(session, change)
        affected = sorted(d for d in set(before) | set(after)
                          if before.get(d, set()) != after.get(d, set()))
        if change.status in LOCKED_PRE_QUOTE:
            await EarlyStageService._reopen_after_locked_edit(
                session, change, user_id, reason.strip(), affected, part_ids)
            return
        if not affected:
            affected = sorted({a.department_id for a in change.assessments
                               if a.rasic_letter in BLOCKING_LETTERS})
        prior = set(change.scope_change_department_ids or [])
        change.scope_changed_after_quote = True
        change.scope_changed_at = datetime.utcnow()
        change.scope_change_reason = reason.strip()
        change.scope_change_department_ids = sorted(prior | set(affected))
        await session.flush()
        await ChangeService.append_changelog(
            session, change, "scope_changed_after_quote",
            f"Impacted items changed after the quote: {reason.strip()}", user_id,
            new_value={"part_ids": sorted(part_ids),
                       "department_ids": affected},
            notes=reason.strip())

    @staticmethod
    def _impact_yes(a: ChangeAssessment) -> bool:
        """The submitted answer said impact yes: a checklist row impacted."""
        d = a.details_dict
        if d.get("impacted") is False:
            return False
        impacts = d.get("impacts")
        return isinstance(impacts, list) and any(
            isinstance(i, dict) and i.get("impacted") for i in impacts)

    @staticmethod
    async def _send_back_assessments(session: AsyncSession, change: ChangeRequest,
                                     department_ids: list[int], user_id: int,
                                     reason: str) -> list[int]:
        """A3-06 (ASSESSMENT_V2): each department here with a submitted
        impact-yes answer gets its assessment row and its engine task back
        (active, due by the task rule), its answer kept for the edit, with the
        reason on the record (details["sent_back"], dropped by its next
        submit). In assessment and, Christoph 2026-10-19, in costing (quoting
        has stepped back to costing before this): there the engine has moved
        past the assessment stage, so only this department steps back: its
        task is active again behind the stage (the instance does not move),
        costing -> quoting waits on it like on any open assessment, and its
        costing (reopened by the caller) is finalized again after its new
        answer. Returns the departments sent back."""
        from app.services import cm_switches, due_rules
        from app.models.workflow import WfInstanceTask
        if (not cm_switches.on("ASSESSMENT_V2")
                or change.status not in SEND_BACK_STATUSES):
            return []
        out: list[int] = []
        now = datetime.utcnow()
        for a in change.assessments:
            if (a.department_id not in department_ids or a.submitted_at is None
                    or a.verdict == "pending" or not EarlyStageService._impact_yes(a)):
                continue
            a.submitted_at = None
            a.submitted_by = None
            a.verdict = "pending"
            a.status = "active"
            kept = a.details_dict
            kept["sent_back"] = {"at": now.isoformat(), "by": user_id,
                                 "reason": reason, "status": change.status}
            a.details = json.dumps(kept)
            if a.wf_instance_task_id is not None:
                task = await session.get(WfInstanceTask, a.wf_instance_task_id)
                if task is not None and task.status != "active":
                    task.status = "active"
                    task.completed_by = None
                    task.completed_at = None
                    task.decision = None
                    task.due_date = due_rules.task_due(now, change, "assessment")
            if a.department_id not in out:
                out.append(a.department_id)
        if out:
            await session.flush()
            await ChangeService.append_changelog(
                session, change, "assessment_sent_back",
                f"Assessment sent back: {reason}", user_id,
                new_value={"department_ids": out}, notes=reason)
        return out

    @staticmethod
    async def _reopen_after_locked_edit(session: AsyncSession, change: ChangeRequest,
                                        user_id: int, reason: str,
                                        affected: list[int], part_ids: list[int]) -> None:
        """C16 (spec §4 "Impact edits after the lock"): the departments whose
        objects moved (every routed R/A one when nothing is traceable) get
        their costing back: a finalized costing reopens (in quoting, the
        change steps back to costing first: no offer went out yet), and each
        is told once what changed. Logged with the reason."""
        from app.services import early_costing
        from app.services.notification_service import NotificationService
        if not affected:
            affected = sorted({a.department_id for a in change.assessments
                               if a.rasic_letter in BLOCKING_LETTERS})
        parts = dict((await session.execute(
            select(Part.id, Part.part_number).where(Part.id.in_(part_ids))
        )).all()) if part_ids else {}
        what = ", ".join(parts.get(p, f"#{p}") for p in part_ids) or "the impacted set"
        if change.status == "quoting" and affected:
            await ChangeService.transition(
                session, change, "costing", user_id,
                reason=f"Impacted items changed ({what}): {reason}; costing "
                       "reopens before the offer goes out")
        reopened = []
        for did in affected:
            if await early_costing.clear_finalization(
                    session, change, did, user_id,
                    f"Impacted items changed ({what}): {reason}"):
                reopened.append(did)
        # A3-06 (spec §4 minimal C16 "technical impact yes reopens
        # assessment"): in assessment, a department whose objects moved and
        # whose submitted answer said impact yes gets its assessment back
        # Christoph 2026-10-19: in costing too (quoting stepped back above)
        sent_back = await EarlyStageService._send_back_assessments(
            session, change, affected, user_id, f"Impacted items changed ({what}): {reason}")
        entry = await ChangeService.append_changelog(
            session, change, "impact_edited_after_lock",
            f"Impacted items changed after the lock ({what}): {reason}", user_id,
            new_value={"part_ids": sorted(part_ids), "department_ids": affected,
                       "costing_reopened": reopened,
                       "assessment_sent_back": sent_back}, notes=reason)
        names = dict((await session.execute(
            select(Department.id, Department.name).where(
                Department.id.in_(affected)))).all()) if affected else {}
        for did in affected:
            # F6: only a department that actually answered (submitted, or a
            # draft somebody started) is told its answer may be stale; a
            # later-stage placeholder row has nothing to check
            if not any(a.department_id == did and (
                    a.submitted_at is not None or a.effective_owner_id is not None)
                    for a in change.assessments):
                continue
            owners = sorted({a.effective_owner_id or a.responsible_id
                             for a in change.assessments
                             if a.department_id == did
                             and (a.effective_owner_id or a.responsible_id)} - {user_id})
            title = f"Impacted items changed after your assessment: {change.change_number}"[:255]
            # R5/R37: a next step that exists. An impact-yes answer is sent
            # back (A3-06); an impact-no one is not reopened: in assessment
            # the department records the effect as a risk on its assessment,
            # in costing its reopened costing takes the figures and the lead
            # the rest.
            submitted = any(a.department_id == did and a.submitted_at is not None
                            for a in change.assessments)
            lead = change.lead_name or "the change lead"
            if did in sent_back:
                step = ("Your assessment is open again: assess the changed set "
                        "and submit again")
            elif not submitted:
                step = "Check your answer before you submit"
            elif change.status == "in_assessment":
                step = ("If it changes your answer, record it as a risk on your "
                        f"assessment ({lead} sees it)")
            else:
                step = ("If it changes your figures, correct your costing; if it "
                        f"changes your technical answer, tell {lead} (an answer "
                        "of no impact is not reopened)")
            body = (f"{what}: {reason}. {step}"
                    + ("; your costing is open again" if did in reopened else "") + ".")
            key = f"impact_edit:{getattr(entry, 'id', 0)}:{did}"
            if owners:
                await NotificationService.notify_once(
                    session, owners, kind="impact_edited", subject_key=key,
                    title=title, body=body, link=f"/changes/{change.id}?tab=assessments")
            else:
                from app.services.change_people import team_owner_ids
                await NotificationService.notify_once(
                    session, await team_owner_ids(session, change.project_id, [did],
                                                  exclude=(user_id,)),
                    kind="impact_edited", subject_key=key,
                    title=title, body=body, link=f"/changes/{change.id}?tab=assessments")
        # A3-06: the lead sees who stepped back and why (the edit may have
        # been a PM member's); the move on waits on these answers
        if sent_back and change.lead_id and change.lead_id != user_id:
            depts = ", ".join(names.get(d, f"#{d}") for d in sent_back)
            nxt = ("the move to quoting waits on " if change.status == "costing"
                   else "costing waits on ")
            await NotificationService.notify_once(
                session, [change.lead_id], kind="assessment_sent_back",
                subject_key=f"sent_back:{getattr(entry, 'id', 0)}",
                title=f"Assessment sent back: {depts} on {change.change_number}"[:255],
                body=(f"{what}: {reason}. {depts} assess the changed set again; "
                      f"{nxt}their new answer."),
                link=f"/changes/{change.id}?tab=assessments")

    @staticmethod
    async def scope_change_state(session: AsyncSession,
                                 change: ChangeRequest) -> Optional[dict]:
        """The post-quote scope change and whether it is covered: a newer
        offer version sent after it, or a transition deviation approved
        after it."""
        if not change.scope_changed_after_quote:
            return None
        from app.services import scope_change_service as scs
        cards = await scs.cards(session, [change.id])
        if cards:
            # §6 [R3]: with cards, the cards say it: covered once no card
            # waits for re-costing or for the offer that carries it
            from app.models.change_scope import SCOPE_UNCOSTED
            uncovered = [c for c in cards if c.status in SCOPE_UNCOSTED]
            return {
                "changed_at": change.scope_changed_at,
                "reason": change.scope_change_reason,
                "department_ids": change.scope_change_department_ids or [],
                "offer_version": None, "covered": not uncovered,
                "covered_by_offer_version": None, "covered_by_deviation_id": None,
                "cards": [c.id for c in uncovered],
                # every uncovered card re-costed at no cost: Sales confirms
                "no_cost": bool(uncovered) and {c.id for c in uncovered}
                <= await scs.no_cost_ids(session, uncovered),
            }
        from app.models.change_offer import ChangeOffer
        offers = (await session.execute(
            select(ChangeOffer).where(ChangeOffer.change_id == change.id,
                                      ChangeOffer.sent_at.isnot(None))
            .order_by(ChangeOffer.version))).scalars().all()
        at = change.scope_changed_at
        covering_offer = next((o for o in offers if at and o.sent_at >= at), None)
        # A4-04 (C6): only an override of this rule covers it, never one that
        # lifted another (an Absorb, Quality's timing OK); a legacy row
        # (guard_key NULL: decided before migration 120 bound overrides to
        # their rule, 118 binds every later decision) still counts
        covering_dev = next(
            (d for d in change.transition_deviations
             if d.status in ("approved", "consumed") and d.decided_at
             and d.guard_key in ("scope_change_uncovered", None)
             and at and d.decided_at >= at), None)
        latest = [o for o in offers if not at or o.sent_at < at]
        version = latest[-1].version if latest else None
        return {
            "changed_at": at,
            "reason": change.scope_change_reason,
            "department_ids": change.scope_change_department_ids or [],
            "offer_version": version,
            "covered": covering_offer is not None or covering_dev is not None,
            "covered_by_offer_version": covering_offer.version if covering_offer else None,
            "covered_by_deviation_id": covering_dev.id if covering_dev else None,
        }

    # ------------------------------------------------------------------
    # Title follows the lead item
    # ------------------------------------------------------------------
    @staticmethod
    async def compose_title(session: AsyncSession,
                            change: ChangeRequest) -> Optional[str]:
        """<our number>[ +n] - <customer number> - <item name>, from the lead
        item. Same rule as StartChangeModal.composeTitle."""
        await session.refresh(change, ["impacted_items"])
        items = change.impacted_items
        if not items:
            return None
        lead = next((i for i in items if i.is_lead), None) or min(
            items, key=lambda i: i.part_id)
        part = await session.get(Part, lead.part_id)
        if part is None:
            return None
        others = len(items) - 1
        ours = f"{part.part_number} +{others}" if others > 0 else part.part_number
        bits = [ours, part.customer_part_number, part.name]
        return " - ".join(b for b in bits if b)[:TITLE_MAX_LENGTH]

    @staticmethod
    async def recompose_title(session: AsyncSession, change: ChangeRequest,
                              user_id: int) -> None:
        """While title_auto holds, the title follows the impacted set; the
        title it replaces stays in the audit."""
        if not change.title_auto:
            return
        title = await EarlyStageService.compose_title(session, change)
        if not title or title == change.title:
            return
        old = change.title
        change.title = title
        await session.flush()
        await ChangeService.append_changelog(
            session, change, "title_recomposed",
            f"Title follows the lead item: {title}", user_id,
            field_name="title", old_value=old, new_value=title)

    @staticmethod
    async def make_lead(session: AsyncSession, change: ChangeRequest,
                        item_id: int, user_id: int) -> ChangeImpactedItem:
        """Make an impacted item the lead. The lead names the change and
        departments are routed against it, so it moves only while the change
        is captured or in scoping."""
        if change.status not in SCOPING_STATUSES:
            raise ChangeError(
                "The lead item is fixed once assessment has started")
        item = await session.get(ChangeImpactedItem, item_id)
        if item is None or item.change_id != change.id:
            raise ChangeError("Impacted item not found")
        if item.is_lead:
            return item
        await session.refresh(change, ["impacted_items"])
        for other in change.impacted_items:
            if other.is_lead:
                other.is_lead = False
        item.is_lead = True
        await session.flush()
        part = await session.get(Part, item.part_id)
        await ChangeService.append_changelog(
            session, change, "impacted_lead_changed",
            f"Lead item is now {part.part_number if part else item.part_id}",
            user_id, new_value={"part_id": item.part_id})
        # The lead is part of the set Development confirmed: moving it is an
        # impacted-set edit and clears the confirmation like any other.
        await ChangeService._reset_impact_confirmation(session, change, user_id)
        await EarlyStageService.recompose_title(session, change, user_id)
        return item

    # ------------------------------------------------------------------
    # P1-1: checklist draft per department
    # ------------------------------------------------------------------
    @staticmethod
    async def _draft_row(session: AsyncSession, change: ChangeRequest,
                         assessment_id: int, user: User) -> ChangeAssessment:
        a = await session.get(ChangeAssessment, assessment_id)
        if a is None or a.change_id != change.id:
            raise ChangeError("Assessment not found on this change")
        if user.effective_role != "admin":
            from app.services.workflow_service import WorkflowService
            if not await WorkflowService.actor_in_department(
                    session, user, a.department_id):
                raise PermissionError(
                    "Only members of the assessed department (or an admin) may "
                    "keep its draft")
        return a

    @staticmethod
    async def save_draft(session: AsyncSession, change: ChangeRequest,
                         assessment_id: int, user: User, draft: dict) -> dict:
        """Keep the department's unfinished checklist in details["draft"].
        Submitting replaces details with the submitted answer, so the draft
        ends there by itself."""
        if not isinstance(draft, dict):
            raise ChangeError("A draft must be an object")
        a = await EarlyStageService._draft_row(session, change, assessment_id, user)
        if change.status != "in_assessment" and not (
                change.status == "costing" and "sent_back" in a.details_dict):
            # A3-06: a department sent back in costing drafts its new answer
            raise ChangeError("Drafts are kept while the change is in assessment")
        if a.submitted_at is not None or a.verdict != "pending":
            raise ChangeError("This assessment is already submitted")
        details = a.details_dict
        # A draft is free JSON: a key only the earlier checklist asked is kept
        # only on a row that was started on it, else a crafted draft would
        # buy the in-flight exemption from the verdict evidence (R4).
        dept = await session.get(Department, a.department_id)
        dept_name = dept.name if dept is not None else None
        det = draft.get("details")
        if (isinstance(det, dict) and isinstance(det.get("impacts"), list)
                and not ChangeService._started_on_legacy_checklist(dept_name, details)):
            legacy = ChangeService.legacy_only_keys(dept_name)
            draft = {**draft, "details": {**det, "impacts": [
                e for e in det["impacts"]
                if not (isinstance(e, dict) and e.get("key") in legacy)]}}
        details["draft"] = {"data": draft,
                            "saved_at": datetime.utcnow().isoformat(),
                            "saved_by": user.id}
        a.details = json.dumps(details)
        await session.flush()
        await EarlyStageService.first_editor_owns(session, change, a, user)
        EarlyStageService.note_owner_edit(a, user)
        await session.flush()
        return EarlyStageService.draft_of(a)

    @staticmethod
    def note_owner_edit(a: ChangeAssessment, user: User) -> None:
        """A6-10 (spec §0 ownership): the owner has started on it, so the
        row reads "X is working on this", not "assigned to X" (routing or a
        hand-over named X before any edit)."""
        if a.effective_owner_id != user.id:
            return
        details = a.details_dict
        if details.get("owner_edited_by") == user.id:
            return
        details["owner_edited_by"] = user.id
        a.details = json.dumps(details)

    @staticmethod
    def owner_started(a: ChangeAssessment) -> bool:
        """The owner edited it (note_owner_edit) or the row is submitted."""
        owner = a.effective_owner_id
        return owner is not None and (
            a.submitted_at is not None
            or a.details_dict.get("owner_edited_by") == owner)

    @staticmethod
    async def costing_edit_owns(session: AsyncSession, change: ChangeRequest,
                                department_id: int, user: User) -> None:
        """A6-10: a costing position saved is the department's work too: the
        first real member who edits it owns the department's row (its
        costing anchor), "X is working on this"."""
        from app.services import early_costing
        anchor = next((a for a in early_costing._rows(change, department_id)
                       if a.verdict in early_costing.COSTING_VERDICTS), None)
        if anchor is None:
            return
        if anchor.effective_owner_id is None and anchor.wf_instance_task_id is None:
            # submitted already (accept refuses that): the first costing
            # editor, a real member not acting as one, owns the row
            from app.services.change_people import is_acting
            from app.services.workflow_service import WorkflowService
            if not is_acting(user) and await WorkflowService._is_department_member(
                    session, user.id, department_id):
                anchor.owner_id = user.id
                anchor.accepted_at = datetime.utcnow()
                from app.services.change_service import ChangeService
                await ChangeService.append_changelog(
                    session, change, "assessment_accepted",
                    f"Assessment {anchor.id} owned by its first costing editor",
                    user.id, new_value={"assessment_id": anchor.id, "owner_id": user.id})
        else:
            await EarlyStageService.first_editor_owns(session, change, anchor, user)
        EarlyStageService.note_owner_edit(anchor, user)
        await session.flush()

    @staticmethod
    async def first_editor_owns(session: AsyncSession, change: ChangeRequest,
                                a: ChangeAssessment, user: User) -> bool:
        """Spec §0 ownership: the first person who works a department's
        task owns it ("Holmes is working on this"); no claim button. Only a
        real member of the department, not acting as one, and only while
        nobody owns it (routing named someone, or a hand-over did). True
        when this call made the user the owner."""
        from app.services.change_people import is_acting
        from app.services.workflow_service import WorkflowService
        if a.effective_owner_id is not None or is_acting(user):
            return False
        if not await WorkflowService._is_department_member(
                session, user.id, a.department_id):
            return False
        from app.services.change_service import ChangeService
        try:
            await ChangeService.accept_assessment(session, change, a.id, user)
        except ChangeError:
            return False
        return True

    @staticmethod
    async def load_draft(session: AsyncSession, change: ChangeRequest,
                         assessment_id: int, user: User) -> dict:
        a = await EarlyStageService._draft_row(session, change, assessment_id, user)
        return EarlyStageService.draft_of(a)

    @staticmethod
    def draft_of(a: ChangeAssessment) -> dict:
        d = a.details_dict.get("draft") or {}
        return {"assessment_id": a.id, "department_id": a.department_id,
                "draft": d.get("data"), "saved_at": d.get("saved_at"),
                "saved_by": d.get("saved_by")}

    # ------------------------------------------------------------------
    # P1-2: the assessment stage is the first routing stage
    # ------------------------------------------------------------------
    @staticmethod
    def first_stage(change: ChangeRequest) -> Optional[int]:
        return min((a.stage_order for a in change.assessments), default=None)

    @staticmethod
    def is_assessment_row(a: ChangeAssessment, first: Optional[int]) -> bool:
        """A row of the assessment proper: the first routing stage, or a
        department somebody added by deviation (its task carries no step).
        Mirrors ChangeRoutingService.blocking_complete."""
        if first is None:
            return False
        return (a.stage_order == first
                or (a.task is not None and a.task.step_id is None)
                or (a.task is None and a.status == "active"))

    @staticmethod
    async def wake_later_stages(session: AsyncSession,
                                change: ChangeRequest) -> None:
        """Entering costing: the stage completed during assessment may now
        hand over to the next routing stage (WorkflowService holds it while
        the change is in assessment)."""
        from app.models.workflow import WfInstance
        from app.services.workflow_service import WorkflowService
        inst = (await session.execute(
            select(WfInstance).where(WfInstance.change_id == change.id,
                                     WfInstance.status == "active")
        )).scalar_one_or_none()
        if inst is not None:
            await WorkflowService._maybe_advance_stage(session, inst)
            # The stage that just started may carry a deviation-added row
            # the engine did not create a task for.
            from app.services.change_routing_service import ChangeRoutingService
            await ChangeRoutingService.repair_stage_tasks(session, change, None)

    @staticmethod
    async def supersede_assessments(session: AsyncSession, change: ChangeRequest,
                                    user_id: int, reason: str) -> None:
        """Back to scoping after a "not feasible" (spec §16 P1-8): the
        routing is rebuilt on the next proceed, so the rows go, but every
        submitted answer stays on the hash-chained record as an
        'assessment_superseded' entry (verdict, notes, checklist, who and
        when, the documents it carried). Its documents stay on the change."""
        from app.models.change import ChangeAttachment
        names = await EarlyStageService._dept_names(
            session, [a.department_id for a in change.assessments])
        done = [a for a in change.assessments
                if a.submitted_at is not None or a.verdict != "pending"]
        for a in done:
            atts = (await session.execute(
                select(ChangeAttachment).where(
                    ChangeAttachment.assessment_id == a.id))).scalars().all()
            for att in atts:
                att.assessment_id = None
            details = a.details_dict
            details.pop("draft", None)
            await ChangeService.append_changelog(
                session, change, "assessment_superseded",
                f"Assessment of {names.get(a.department_id, a.department_id)} "
                f"superseded ({cm_labels.label('verdict', a.verdict)}): {reason}",
                user_id,
                old_value={
                    "assessment_id": a.id, "department_id": a.department_id,
                    "department_name": names.get(a.department_id),
                    "stage_order": a.stage_order, "rasic_letter": a.rasic_letter,
                    "verdict": a.verdict, "notes": a.notes,
                    "conditions": a.conditions, "details": details,
                    "submitted_by": a.submitted_by,
                    "submitted_at": a.submitted_at.isoformat() if a.submitted_at else None,
                    "attachment_ids": [x.id for x in atts]},
                notes=reason)
        await session.flush()
        await ChangeService.append_changelog(
            session, change, "back_to_scoping",
            f"Back to scoping after 'not feasible': {reason}", user_id,
            new_value={"reason": reason,
                       "superseded_assessment_ids": [a.id for a in done]},
            notes=reason)

    # ------------------------------------------------------------------
    # Stage state: the cockpit's data (P1-5 .. P1-8, P2)
    # ------------------------------------------------------------------
    @staticmethod
    async def _dept_names(session: AsyncSession, ids) -> dict[int, str]:
        ids = {i for i in ids if i is not None}
        if not ids:
            return {}
        return {i: n for i, n in (await session.execute(
            select(Department.id, Department.name).where(Department.id.in_(ids))))}

    @staticmethod
    async def _user_names(session: AsyncSession, ids) -> dict[int, str]:
        ids = {i for i in ids if i is not None}
        if not ids:
            return {}
        return {i: (f or u) for i, f, u in (await session.execute(
            select(User.id, User.full_name, User.username).where(User.id.in_(ids))))}

    @staticmethod
    async def assessment_state(session: AsyncSession, change: ChangeRequest,
                               user: User) -> Optional[dict]:
        if change.routing is None and not change.assessments:
            return None
        first = EarlyStageService.first_stage(change)
        rows = [a for a in change.assessments
                if EarlyStageService.is_assessment_row(a, first)]
        from app.services.risk_types import labels_for_keys
        concerns = [c for c in change.concerns
                    if c.kind == "risk" and c.is_open]
        names = await EarlyStageService._dept_names(
            session, [a.department_id for a in rows]
            + [c.department_id for c in concerns])
        type_labels = await labels_for_keys(session, {c.risk_type for c in concerns})

        def done(a):
            return (a.effective_status in ("submitted", "waived")
                    or a.submitted_at is not None or a.verdict != "pending")

        blocking = [a for a in rows if a.rasic_letter in BLOCKING_LETTERS]
        submitted = [a for a in blocking if done(a)]
        waiting = [a for a in blocking if not done(a)]
        ppt = {att.assessment_id for att in change.attachments
               if att.kind == "change_ppt" and att.assessment_id is not None}
        by_dept_rows: dict[int, list] = {}
        for a in change.assessments:
            by_dept_rows.setdefault(a.department_id, []).append(a.id)
        risks_by_dept: dict[int, int] = {}
        for c in concerns:
            risks_by_dept[c.department_id] = risks_by_dept.get(c.department_id, 0) + 1

        def dept(a):
            return {"department_id": a.department_id,
                    "department_name": names.get(a.department_id),
                    "assessment_id": a.id, "rasic_letter": a.rasic_letter}

        not_feasible = [
            {**dept(a),
             "has_change_ppt": any(i in ppt for i in by_dept_rows.get(a.department_id, []))}
            for a in rows if a.verdict == "not_feasible"]
        declined = [
            {**dept(a), "to_letter": a.pending_rasic_letter}
            for a in rows if a.pending_rasic_letter]
        verdicts = [
            {**dept(a), "verdict": a.verdict,
             "verdict_label": cm_labels.label("verdict", a.verdict),
             "open_risks": risks_by_dept.get(a.department_id, 0)}
            for a in rows if done(a)]
        risks = [{"id": c.id, "department_id": c.department_id,
                  "department_name": names.get(c.department_id),
                  "risk_type": c.risk_type,
                  "risk_type_label": type_labels.get(c.risk_type),
                  "severity": c.severity, "note": c.note,
                  "checklist_key": c.checklist_key} for c in concerns]
        all_submitted = bool(blocking) and not waiting
        routing_pending = (change.routing is not None
                           and change.routing.deviation_status == "pending_approval")
        rights = await EarlyStageService.transition_refusal(
            session, change, user, "costing") is None
        # esc P2-3: who owns each waiting row: whoever took it, else the
        # project team's responsible (else its backup)
        from app.services.project_team_service import _responsible
        waiting_rows = []
        for a in waiting:
            row = dept(a)
            owner = a.effective_owner_name
            if not owner:
                r = await _responsible(session, change.project_id, a.department_id)
                owner = r[1] if r else None
            row["owner_name"] = owner
            waiting_rows.append(row)
        return {
            "first_stage": first,
            "total": len(blocking),
            "submitted": len(submitted),
            "all_submitted": all_submitted,
            "waiting_on": waiting_rows,
            "not_feasible": not_feasible,
            "declined_pending": declined,
            "verdicts": verdicts,
            "open_risks": risks,
            "routing_deviation_pending": routing_pending,
            "can_close": (change.status == "in_assessment" and all_submitted
                          and not not_feasible and not routing_pending
                          and rights),
        }

    @staticmethod
    async def routing_deviation_state(session: AsyncSession,
                                      change: ChangeRequest,
                                      user: User) -> Optional[dict]:
        """Who decides the pending routing deviation, in words the wait row
        can use: a bundle the lead filed none of is the lead's call; once the
        lead filed any request of it, Project Management's (anyone who filed
        none). The same rule as user_can_decide_deviation, over the same
        proposers."""
        routing = change.routing
        if routing is None or routing.deviation_status != "pending_approval":
            return None
        from app.services.change_routing_service import ChangeRoutingService, _pending_proposers
        proposer = routing.deviation_proposed_by
        proposers = await _pending_proposers(session, routing)
        names = await EarlyStageService._user_names(session, [proposer, change.lead_id])
        proposer_is_lead = change.lead_id is not None and change.lead_id in proposers
        from app.services.change_service import ChangeService
        lead_idle = change.lead_id is not None and bool(
            await ChangeService.leadless_ids(session, [change]))
        if change.lead_id is None:
            decider, decider_id = "pm", None
            text = ("Routing change pending: the change has no lead, waiting "
                    "for Project Management to decide")
        elif proposer_is_lead or lead_idle:
            decider, decider_id = "pm", None
            text = ("Routing change includes a request by the change lead: waiting for "
                    "Project Management to decide" if proposer_is_lead else
                    "Routing change pending: the change lead cannot act, waiting "
                    "for Project Management to decide")
        else:
            decider, decider_id = "lead", change.lead_id
            text = ("Routing change pending: waiting for the change lead "
                    f"({names.get(change.lead_id)}) to decide")
        return {
            "status": routing.deviation_status,
            "reason": routing.deviation_note,
            "proposed_by": proposer,
            "proposed_by_name": names.get(proposer),
            "proposer_is_lead": proposer_is_lead,
            "decider": decider,
            "decider_user_id": decider_id,
            "decider_name": names.get(decider_id) if decider_id else None,
            "can_decide": ChangeRoutingService.user_can_decide_deviation(
                change, routing, user.id,
                acting=is_acting(user), proposers=proposers, lead_idle=lead_idle,
                pm_ok=await ChangeRoutingService.deviation_pm_ok(session, user)),
            "text": text,
        }

    @staticmethod
    async def end_state(session: AsyncSession,
                        change: ChangeRequest) -> Optional[dict]:
        """Rejected (also after it was closed) and cancelled are end states
        of their own: where the flow stopped, when, by whom, why. Read from
        the status changelog."""
        if change.status not in ("rejected", "cancelled", "closed"):
            return None
        hops = (await session.execute(
            select(ChangeChangelog).where(
                ChangeChangelog.change_id == change.id,
                ChangeChangelog.field_name == "status")
            .order_by(ChangeChangelog.performed_at, ChangeChangelog.id)
        )).scalars().all()

        def val(raw):
            try:
                return json.loads(raw) if raw is not None else None
            except (TypeError, ValueError):
                return raw

        seq = [(val(h.old_value), val(h.new_value), h) for h in hops]
        kind = None
        if change.status in ("rejected", "cancelled"):
            kind = change.status
        elif seq and seq[-1][1] == "closed" and seq[-1][0] == "rejected":
            kind = "rejected"
        if kind is None:
            return None
        idx = max((i for i, (_, new, _h) in enumerate(seq) if new == kind),
                  default=None)
        stopped_at, at, by = None, None, None
        if idx is not None:
            stopped_at, _, hop = seq[idx]
            at, by = hop.performed_at, hop.performed_by
            # A hold is not a stage: look through it to the stage it held.
            j = idx
            while stopped_at == "on_hold" and j > 0:
                j -= 1
                if seq[j][1] == "on_hold":
                    stopped_at = seq[j][0]
        names = await EarlyStageService._user_names(session, [by])
        reason = (change.cancellation_reason if kind == "cancelled"
                  else change.rejection_reason)
        return {
            "kind": kind,
            "status": change.status,
            "closed": change.status == "closed",
            "stopped_at": stopped_at,
            "stopped_at_label": cm_labels.label("status", stopped_at) if stopped_at else None,
            "at": at,
            "by": by,
            "by_name": names.get(by),
            "reason": reason,
            "label": cm_labels.label("status", kind),
        }

    @staticmethod
    async def stage_state(session: AsyncSession, change: ChangeRequest,
                          user: User) -> dict:
        from app.services.meeting_service import MeetingService
        assessment = await EarlyStageService.assessment_state(session, change, user)
        routing_dev = await EarlyStageService.routing_deviation_state(
            session, change, user)
        end = await EarlyStageService.end_state(session, change)
        scope = await EarlyStageService.scope_change_state(session, change)
        live = change.status not in ("released", "closed", "rejected", "cancelled")
        waits: list[dict] = []

        if live and change.lead_id is None:
            waits.append({"kind": "no_lead",
                          "text": "No lead assigned: Project Management picks one",
                          "target_tab": "overview"})
        if change.status == "captured":
            missing = await ChangeService.kickoff_missing(session, change)
            if missing:
                waits.append({"kind": "kickoff_missing",
                              "text": "Capture incomplete: missing " + ", ".join(missing),
                              "missing": missing, "target_tab": "overview"})
        open_concerns = MeetingService.open_concerns(change) if live else []
        votes = [c for c in open_concerns if c.kind == "reject_proposal"]
        if votes:
            who = ", ".join(sorted({c.raised_by_name or f"user {c.raised_by}"
                                    for c in votes}))
            waits.append({"kind": "open_cancel_votes",
                          "text": f"{len(votes)} open cancel vote(s) from {who}",
                          "concern_ids": [c.id for c in votes],
                          "target_tab": "scoping"})
        unanswered = [c for c in ChangeService.unanswered_questions(change)] if live else []
        if unanswered:
            # The kind keeps its old name for the UI; the question is the
            # asking side's, answered by them, Sales or Project Management.
            n_cust = sum(1 for c in unanswered if c.answer_from == "customer")
            # F8: a customer question waits on Sales (the Sales contact)
            sales = (f"Sales ({change.sales_owner_name})"
                     if getattr(change, "sales_owner_name", None) else "Sales")
            text = (f"Waiting on {sales}: {n_cust} customer question(s)"
                    if n_cust == len(unanswered)
                    else f"Waiting on an answer to {len(unanswered)} open question(s)"
                    + (f", {n_cust} with {sales}" if n_cust else ""))
            waits.append({"kind": "waiting_on_sales_answer",
                          "text": text,
                          "concern_ids": [c.id for c in unanswered],
                          "target_tab": "scoping"})
        if (change.status == "scoping" and change.impact_confirmed_at is None
                and change.impact_confirm_step):
            from app.services import mother_plants as mp
            if mp.is_mother_plant(change):
                # no proceed meeting on this track: the lock is what
                # scoping -> approved waits on (approval_blocker)
                waits.append({"kind": "impact_not_locked",
                              "text": ("Impacted set is not locked: Development "
                                       "confirms the impacted items"),
                              "target_tab": "impacted"})
        if change.status == "scoping":
            from app.services import mother_plants as mp
            # A mother-plant change has no cost carrier: its scoping record
            # only says who is informed (spec §14).
            open_meetings = [] if mp.is_mother_plant(change) else \
                [m for m in change.meetings if m.decision is None]
            if open_meetings and all(m.cost_carrier is None for m in open_meetings):
                waits.append({"kind": "cost_carrier_unconfirmed",
                              "text": "Cost carrier not confirmed at the scoping meeting",
                              "target_tab": "scoping"})
        if change.status == "in_assessment" and assessment is not None:
            if assessment["waiting_on"]:
                names = ", ".join(
                    (f"{d['owner_name']} ({d['department_name']})" if d.get("owner_name")
                     else d["department_name"] or str(d["department_id"]))
                    for d in assessment["waiting_on"])
                waits.append({"kind": "assessment_waiting",
                              "text": (f"Assessment: waiting on {names} "
                                       f"({assessment['submitted']}/{assessment['total']})"),
                              "target_tab": "assessments"})
            for d in assessment["declined_pending"]:
                waits.append({"kind": "declined_pending",
                              "text": f"{d['department_name']}: declined, awaiting decision",
                              "department_id": d["department_id"],
                              "target_tab": "assessments"})
            for d in assessment["not_feasible"]:
                waits.append({"kind": "not_feasible",
                              "text": (f"{d['department_name']}: not feasible "
                                       + ("(Change PPT)" if d["has_change_ppt"]
                                          else "(no Change PPT)")),
                              "department_id": d["department_id"],
                              "assessment_id": d["assessment_id"],
                              "has_change_ppt": d["has_change_ppt"],
                              "target_tab": "assessments"})
        if routing_dev is not None and live:
            waits.append({"kind": "routing_deviation_pending",
                          "text": routing_dev["text"], "target_tab": "assessments"})
        if scope is not None and not scope["covered"] and live:
            v = scope["offer_version"]
            # R5: the exit that works at this stage (a supplement after
            # approval; nothing to price when every department said no cost)
            if scope.get("no_cost"):
                exit_ = ("Sales confirms it to the customer at no price change, "
                         "or an override")
            elif change.status in ("approved", "in_implementation", "in_validation"):
                exit_ = "send a supplement, or an override"
            else:
                exit_ = "new offer version, or an override"
            waits.append({"kind": "scope_not_covered",
                          "text": (f"Offer v{v} no longer covers the scope: "
                                   if v else "The offer no longer covers the scope: ")
                          + exit_ + " (OK of Project Management or Management)",
                          "target_tab": "offer"})

        from app.services.price_redaction import PriceViewer
        # HARD #8 (P9): the internal approval's button follows the rule
        approver_owes = (
            not change.customer_relevant and change.status in ("costing", "quoted")
            and (change.internal_approved_at is None
                 or await ChangeService.internal_reapproval_owed(session, change))
            and await ChangeService.user_can_approve_internal_costs(
                session, user, change))
        # A3-09 (R24): C5 holds the approval: the card shows why and the
        # override action instead of a button the backend refuses
        internal_hold = (await ChangeService.internal_approval_hold(session, change)
                         if approver_owes else None)
        can_approve_internal = approver_owes and internal_hold is None
        internal_hold_override = bool(internal_hold) and (
            await EarlyStageService.override_ask_refusal(
                session, change, user, "approved") is None)
        # §5 card: whether volume, saving and basis are asked (any cost at
        # all), served so an approver without price view (P9 deputy) gets
        # the fields the backend requires, without the money (R24)
        internal_needs_money = None
        if can_approve_internal and _v2():
            from app.services.cost_service import CostService
            summ = await CostService.summation(session, change)
            internal_needs_money = abs(summ["totals"]["grand_total"] or 0) > 0.004
        out = {
            "change_id": change.id,
            "status": change.status,
            "status_label": cm_labels.label("status", change.status),
            "can_transition": await EarlyStageService.transition_rights(
                session, change, user),
            "transition_blocks": (await EarlyStageService.transition_blocks(
                session, change) if live else {}),
            "can_edit_impact": (
                change.status not in IMPACT_LOCKED_STATUSES
                and await EarlyStageService.impact_edit_refusal(
                    session, change, user) is None),
            "impact_edit_needs_reason": EarlyStageService.post_quote(change) or (
                change.status in LOCKED_PRE_QUOTE and _v2()),
            # C16: before the offer the reason reopens the departments' costing
            "impact_edit_reopens": change.status in LOCKED_PRE_QUOTE and _v2(),
            "lead_assigned": change.lead_id is not None,
            # Christoph 2026-10-28: an assessing department pulls in who it needs
            "can_pull_in": await _may_pull_in(session, change, user),
            # One price rule (PriceViewer) for the API and the cost cards.
            "can_see_prices": await PriceViewer(session, user).may_read(change),
            "can_approve_internal": can_approve_internal,
            "internal_approval_hold": internal_hold,
            "internal_hold_can_override": internal_hold_override,
            "internal_needs_money": internal_needs_money,
            # ... and names who approves (never the raiser), for the card
            "internal_approvers": (
                await ChangeService.internal_approver_text(session, change)
                if not change.customer_relevant else None),
            "can_record_meeting": (
                change.status == "scoping"
                and await EarlyStageService._may_record_meeting(session, change, user)),
            "title_auto": bool(change.title_auto),
            "assessment": assessment,
            "routing_deviation": routing_dev,
            "end_state": end,
            "scope_change": scope,
            "waits": waits,
            # Christoph 2026-11-09: assessment & costing runs on its own
            # (X of Y departments finished, who is open, what holds it)
            "auto_advance": await _auto_state(session, change),
        }
        if user.effective_role == "viewer":
            # R24 (A1-03): a read-only user, a viewer named as lead too,
            # writes nothing: every write flag is off so the page offers no
            # button the auth layer refuses with 403
            out.update({"can_edit_impact": False, "can_record_meeting": False, "can_pull_in": False,
                        "can_approve_internal": False,
                        "internal_hold_can_override": False})
            if isinstance(out.get("assessment"), dict):
                out["assessment"] = {**out["assessment"], "can_close": False}
            if isinstance(out.get("routing_deviation"), dict):
                out["routing_deviation"] = {**out["routing_deviation"],
                                            "can_decide": False}
        return out

    @staticmethod
    async def _may_record_meeting(session, change, user) -> bool:
        """Mirrors MeetingService._authz: the change lead, PM, admin."""
        from app.services.meeting_service import MeetingService
        from app.services.change_people import holds_lead
        if holds_lead(change, user):
            return True
        return await MeetingService.user_is_pm(session, user)

    # ------------------------------------------------------------------
    # Lead picker candidates
    # ------------------------------------------------------------------
    @staticmethod
    async def lead_candidates(session: AsyncSession,
                              change: ChangeRequest) -> list[dict]:
        """[{id, name, department, is_default}]: active users of the change's
        organization in the Project Manager department, plus the current
        lead. is_default marks the project's Project Manager responsible
        (the project team's standard PM), sorted first. Duplicate names get
        the username added so two people never read the same."""
        from app.models.entities import Plant, Project
        from app.models.workflow import UserDepartment
        from app.services.project_team_service import ProjectTeamService
        org_id = (await session.execute(
            select(Plant.organization_id).join(Project, Project.plant_id == Plant.id)
            .where(Project.id == change.project_id))).scalar_one_or_none()
        pm_id = (await session.execute(
            select(Department.id).where(Department.name == "Project Manager")
        )).scalar_one_or_none()
        default_id = await ProjectTeamService.responsible_user_id(
            session, change.project_id, "Project Manager")
        users: dict[int, tuple] = {}
        if pm_id is not None:
            q = (select(User).join(UserDepartment, UserDepartment.user_id == User.id)
                 .where(UserDepartment.department_id == pm_id,
                        User.is_active.is_(True)))
            if org_id is not None:
                q = q.where(User.organization_id == org_id)
            for u in (await session.execute(q)).scalars().all():
                users[u.id] = (u, "Project Manager")
        if change.lead_id is not None and change.lead_id not in users:
            lead = await session.get(User, change.lead_id)
            if lead is not None:
                depts = [n for (n,) in (await session.execute(
                    select(Department.name)
                    .join(UserDepartment, UserDepartment.department_id == Department.id)
                    .where(UserDepartment.user_id == lead.id)
                    .order_by(Department.name))).all()]
                users[lead.id] = (lead, ", ".join(depts) or None)
        base = {uid: (u.full_name or u.username) for uid, (u, _) in users.items()}
        counts: dict[str, int] = {}
        for n in base.values():
            counts[n.lower()] = counts.get(n.lower(), 0) + 1
        out = []
        for uid, (u, dept) in users.items():
            name = base[uid]
            if counts[name.lower()] > 1 and u.username and u.username != name:
                name = f"{name} ({u.username})"
            out.append({"id": uid, "name": name, "department": dept,
                        "is_default": uid == default_id,
                        "is_current": uid == change.lead_id})
        return sorted(out, key=lambda r: (
            not r["is_current"], not r["is_default"], r["name"].lower()))

    @staticmethod
    async def sales_owner_candidates(session: AsyncSession,
                                     change: ChangeRequest) -> list[dict]:
        """C10: [{id, name, is_default, is_current}] for the Sales contact
        picker: active Sales members of the change's organization, the
        current owner first, then the project's Sales responsible."""
        from app.models.workflow import UserDepartment
        from app.services.change_people import change_org_id
        from app.services.project_team_service import ProjectTeamService
        sales_id = (await session.execute(
            select(Department.id).where(Department.name == "Sales",
                                        Department.is_active.is_(True)))
        ).scalar_one_or_none()
        if sales_id is None:
            return []
        q = (select(User).join(UserDepartment, UserDepartment.user_id == User.id)
             .where(UserDepartment.department_id == sales_id, User.is_active.is_(True)))
        org_id = await change_org_id(session, change)
        if org_id is not None:
            q = q.where(User.organization_id == org_id)
        default_id = await ProjectTeamService.responsible_user_id(
            session, change.project_id, "Sales")
        users = (await session.execute(q)).scalars().all()
        counts: dict[str, int] = {}
        for u in users:
            n = (u.full_name or u.username).lower()
            counts[n] = counts.get(n, 0) + 1
        out = []
        for u in users:
            name = u.full_name or u.username
            if counts[name.lower()] > 1 and u.username and u.username != name:
                name = f"{name} ({u.username})"
            out.append({"id": u.id, "name": name, "is_default": u.id == default_id,
                        "is_current": u.id == change.sales_owner_id})
        return sorted(out, key=lambda r: (
            not r["is_current"], not r["is_default"], r["name"].lower()))

    # ------------------------------------------------------------------
    # Served-by objects for parts, before routing exists
    # ------------------------------------------------------------------
    @staticmethod
    async def impact_objects(session: AsyncSession, change: ChangeRequest,
                             part_ids: list[int]) -> dict:
        """The objects that serve the given parts (tools, their stations,
        EOAT and gauges, equipment...), by the same two-hop relation walk
        as the assessment buckets, so the impact tree can show parts ->
        tools during scoping, before any department is routed.

        {"parts": [{"part_id", "served_by": [{id, number, name, category,
        type, via_part_id}]}], "departments": [{"department_name",
        "objects": [...]}]}"""
        from app.models.part import PartRelation
        wanted = {p for (p,) in (await session.execute(
            select(Part.id).where(Part.project_id == change.project_id,
                                  Part.id.in_(set(part_ids))))).all()} if part_ids else set()

        async def step(ids):
            if not ids:
                return {}
            rows = (await session.execute(select(PartRelation).where(
                PartRelation.from_part_id.in_(ids) | PartRelation.to_part_id.in_(ids)
            ))).scalars().all()
            out: dict[int, set] = {}
            for r in rows:
                if r.from_part_id in ids:
                    out.setdefault(r.from_part_id, set()).add(r.to_part_id)
                if r.to_part_id in ids:
                    out.setdefault(r.to_part_id, set()).add(r.from_part_id)
            return out

        found: dict[int, int] = {}
        for pid, others in (await step(set(wanted))).items():
            for o in others:
                if o not in wanted:
                    found.setdefault(o, pid)
        parts = {p.id: p for p in (await session.execute(
            select(Part).where(Part.id.in_(set(found) | wanted)))).scalars().all()}
        tools = {pid for pid in found if parts.get(pid) is not None
                 and parts[pid].item_category == "tool"}
        for tid, others in (await step(tools)).items():
            for o in others:
                if o not in wanted and o not in found:
                    found[o] = found[tid]
        missing = set(found) - set(parts)
        if missing:
            parts.update({p.id: p for p in (await session.execute(
                select(Part).where(Part.id.in_(missing)))).scalars().all()})

        def obj(p, via):
            return {"id": p.id, "number": p.part_number, "name": p.name,
                    "category": p.item_category,
                    "type": ChangeService._OBJECT_TYPE_BY_CATEGORY.get(
                        p.item_category, p.item_category),
                    "via_part_id": via}

        by_part: dict[int, list] = {pid: [] for pid in sorted(wanted)}
        for oid, via in sorted(found.items()):
            p = parts.get(oid)
            if p is not None:
                by_part.setdefault(via, []).append(obj(p, via))
        departments = []
        for dname, cats in ChangeService._DOMAIN_BY_DEPARTMENT.items():
            objs = [o for lst in by_part.values() for o in lst if o["category"] in cats]
            objs += [obj(parts[p], p) for p in sorted(wanted)
                     if p in parts and parts[p].item_category in cats]
            if objs:
                departments.append({"department_name": dname, "objects": objs})
        return {"parts": [{"part_id": pid, "served_by": lst}
                          for pid, lst in by_part.items()],
                "departments": departments}

    # ------------------------------------------------------------------
    # P1-9: the change's own audit trail
    # ------------------------------------------------------------------
    @staticmethod
    async def audit_condition(session: AsyncSession, change: ChangeRequest):
        """AuditLog rows that belong to this change by ENTITY, not by the
        change-number text (a reused number would pull another change's
        history in): the change itself, its workflow instances (the change
        scoped ones and the ECN flows on revisions it originated) and those
        revisions."""
        from app.models.entities import AuditLog
        from app.models.part import PartRevision
        from app.models.workflow import WfInstance
        rev_ids = [r for (r,) in (await session.execute(
            select(PartRevision.id).where(
                PartRevision.originating_change_id == change.id))).all()]
        inst_cond = WfInstance.change_id == change.id
        if rev_ids:
            inst_cond = inst_cond | WfInstance.part_revision_id.in_(rev_ids)
        inst_ids = [i for (i,) in (await session.execute(
            select(WfInstance.id).where(inst_cond))).all()]
        conds = [and_(AuditLog.entity_type == "change",
                      AuditLog.entity_id == change.id)]
        if inst_ids:
            conds.append(and_(AuditLog.entity_type == "wf_instance",
                              AuditLog.entity_id.in_(inst_ids)))
        if rev_ids:
            conds.append(and_(AuditLog.entity_type == "part_revision",
                              AuditLog.entity_id.in_(rev_ids)))
        return or_(*conds)

    # ------------------------------------------------------------------
    # P2: attendee list without non-person entries
    # ------------------------------------------------------------------
    NON_PERSON_PREFIXES = ("admin", "smoke", "live-verify", "verify", "e2e",
                           "test", "plm2-service", "service", "system", "bot")

    @staticmethod
    def is_person_contact(entry: dict, *, is_user: bool = False) -> bool:
        """A contact the attendee picker should offer: a real mailbox, not a
        service token, a smoke-test or an admin account.

        is_user: the entry is an actual PLM2 User row (a local user, or a hub
        entry resolved to one by email). Its mail domain proves nothing then:
        a real colleague on an on-prem ``.local`` or a seeded example.com
        address is still a person; only the name checks apply."""
        email = (entry.get("email") or "").strip().lower()
        name = (entry.get("name") or "").strip().lower()
        if "@" not in email and not is_user:
            return False
        local, _, domain = email.partition("@")
        if not is_user and (domain.endswith(".local")
                            or domain in ("example.com", "example.org")):
            return False
        username = (entry.get("username") or "").strip().lower()
        for probe in (local, username, name):
            if not probe:
                continue
            if any(probe == p or probe.startswith(p + "-") or probe.startswith(p + ".")
                   or probe.startswith(p + "_") or (p in ("admin", "e2e") and probe.startswith(p))
                   for p in EarlyStageService.NON_PERSON_PREFIXES):
                return False
            if "service" in probe or "token" in probe:
                return False
        return True


async def _may_pull_in(session, change, user) -> bool:
    from app.services.change_routing_service import ChangeRoutingService
    return await ChangeRoutingService.may_pull_in(session, change, user)


async def _auto_state(session: AsyncSession, change: ChangeRequest) -> Optional[dict]:
    from app.services import auto_advance
    return await auto_advance.state(session, change)
