/**
 * MyTasksPage - everything waiting on the caller, in one list
 */

import { useState } from 'react';
import { Link, useNavigate } from 'react-router-dom';
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import { useDepartments, useMyTasks } from '../hooks/queries/useWorkflows';
import { LoadingSkeleton } from '../components/common/LoadingSkeleton';
import EscalationsCard from '../components/EscalationsCard';
import LateInMyDepartments from '../components/LateInMyDepartments';
import LopInMyDepartments from '../components/lop/LopInMyDepartments';
import { rasicColors, shownLetters } from '../lib/constants';
import { formatCalendarDate, formatDate } from '../lib/format';
import { DeadlineChip } from '../components/changes/DeadlineChip';
import { btnSm } from '../components/common/buttonStyles';
import EmptyState from '../components/common/EmptyState';
import { toastError } from '../lib/apiError';
import { AlertTriangle, BookOpen, ClipboardList, FileText, ListTodo } from 'lucide-react';
import { STATUS_LABELS } from '../lib/changeStatus';
import { humanize, taskKindLabel } from '../lib/humanLabels';
import { dueNote, foldChangeTasks, lateHint, foldWorkflowTasks, isBackup, lopByUrgency, mainFirst, type FoldedWorkflowTask } from '../lib/myTasks';
import { lopApi, lopOverviewKeys } from '../api/lop';
import { dueLabel, escalationReason, pdbTopicUrl, shortDay, STATUS_LABEL } from '../lib/lop';
import { lopErrorMessage } from '../components/lop/useLopWrite';
import BackupChip, { CoveringChip } from '../components/common/BackupChip';
import client from '../api/client';
import { changesApi } from '../api/changes';
import CustomerCopy from '../components/changes/scoping/CustomerCopy';
import { t } from '../i18n/cmLabels';
import type { ChangeTask } from '../types/change';
import { projectLabel } from '../lib/project';
import { toast } from 'sonner';
import FormPanel from '../forms/FormPanel';
import IntakeSection from '../components/intake/IntakeSection';
import CostSheetReviewTask from '../components/costSheet/CostSheetReviewTask';
import { useMyTaskCounts } from '../hooks/queries/useOpenTaskCount';
import { LIVE_REFETCH_MS } from '../lib/invalidateCosting';
import { useIsReadOnlyViewer } from '../hooks/queries/useEffectiveRole';

interface MyLessonAction {
  id: number;
  description: string;
  due_date: string | null;
  overdue: boolean;
  lesson_id: number;
  lesson_title: string;
  lesson_status: string;
  lesson_severity: string;
}

function LessonActionsSection() {
  const navigate = useNavigate();
  const queryClient = useQueryClient();

  const { data: actions = [] } = useQuery({
    queryKey: ['my-lesson-actions'],
    queryFn: async () => (await client.get('/v1/lessons/my-actions')).data as MyLessonAction[],
    refetchInterval: 60_000,
  });

  const complete = useMutation({
    mutationFn: async (actionId: number) =>
      client.patch(`/v1/lessons/actions/${actionId}`, { status: 'done' }),
    onSuccess: () => {
      toast.success('Lesson action marked done');
      queryClient.invalidateQueries({ queryKey: ['my-lesson-actions'] });
    },
    onError: (error: unknown) => toastError(error, 'Could not mark the lesson action done'),
  });

  if (actions.length === 0) return null;

  return (
    <div>
      <h2 className="mb-2 flex items-center gap-2 text-sm font-semibold uppercase tracking-wide text-slate-300">
        <BookOpen aria-hidden="true" size={14} className="text-slate-400" />Lesson actions ({actions.length})
      </h2>
      <div className="bg-slate-800 border border-slate-700 rounded-lg overflow-hidden">
        <table className="w-full text-sm">
          <thead>
            <tr className="border-b border-slate-700 bg-slate-900">
              <th className="text-left px-4 py-3 text-slate-400 font-medium">Action</th>
              <th className="text-left px-4 py-3 text-slate-400 font-medium">Lesson</th>
              <th className="text-left px-4 py-3 text-slate-400 font-medium">Due</th>
              <th className="px-4 py-3" />
            </tr>
          </thead>
          <tbody>
            {actions.map((a) => (
              <tr key={a.id} className="border-b border-slate-700 last:border-0 hover:bg-slate-700/30">
                <td className="px-4 py-3 text-slate-100">{a.description}</td>
                <td className="px-4 py-3">
                  <button
                    onClick={() => navigate(`/lessons?lesson=${a.lesson_id}`)}
                    className="text-sky-400 hover:text-sky-300 underline underline-offset-2 text-left"
                  >
                    {a.lesson_title}
                  </button>
                  <span className="text-xs text-slate-500 ml-2">{a.lesson_status.replace(/_/g, ' ')}</span>
                </td>
                <td className="px-4 py-3 text-xs"><DueCell due={a.due_date} overdue={a.overdue} /></td>
                <td className="px-4 py-3 text-right">
                  <button
                    onClick={() => complete.mutate(a.id)}
                    disabled={complete.isPending}
                    className={btnSm.secondary}
                  >
                    Mark done
                  </button>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}

interface MySepItem {
  id: number;
  item_no: number;
  title_en: string;
  department: string;
  project_id: number;
  project_name: string;
  gate_code: string;
  gate_target_date: string | null;
}

function SepItemsSection() {
  const navigate = useNavigate();
  const queryClient = useQueryClient();

  const { data: items = [] } = useQuery({
    queryKey: ['my-sep-items'],
    queryFn: async () => (await client.get('/v1/sep/my-items')).data as MySepItem[],
    refetchInterval: 60_000,
  });

  const markDone = useMutation({
    mutationFn: async (itemId: number) =>
      client.patch(`/v1/sep/items/${itemId}`, { status: 'done' }),
    onSuccess: () => {
      toast.success('Work package done');
      queryClient.invalidateQueries({ queryKey: ['my-sep-items'] });
      queryClient.invalidateQueries({ queryKey: ['sep'] });
    },
    onError: (error: unknown) => toastError(error, 'Could not mark the work package done'),
  });

  if (items.length === 0) return null;

  return (
    <div>
      <h2 className="mb-2 flex items-center gap-2 text-sm font-semibold uppercase tracking-wide text-slate-300">
        <ClipboardList aria-hidden="true" size={14} className="text-slate-400" />SEP work packages ({items.length})
      </h2>
      <div className="bg-slate-800 border border-slate-700 rounded-lg overflow-hidden">
        <table className="w-full text-sm">
          <thead>
            <tr className="border-b border-slate-700 bg-slate-900">
              <th className="text-left px-4 py-3 text-slate-400 font-medium">Work Package</th>
              <th className="text-left px-4 py-3 text-slate-400 font-medium">Project / Gate</th>
              <th className="text-left px-4 py-3 text-slate-400 font-medium">Gate Target</th>
              <th className="px-4 py-3" />
            </tr>
          </thead>
          <tbody>
            {items.map((i) => (
              <tr key={i.id} className="border-b border-slate-700 last:border-0 hover:bg-slate-700/30">
                <td className="px-4 py-3 text-slate-100">
                  {i.title_en}
                  <span className="text-xs text-slate-500 ml-2">{i.department}</span>
                </td>
                <td className="px-4 py-3">
                  <button
                    onClick={() => navigate(`/projects/${i.project_id}`)}
                    className="text-sky-400 hover:text-sky-300 underline underline-offset-2 text-left"
                  >
                    {i.project_name}
                  </button>
                  <span className="text-xs text-slate-500 ml-2">{i.gate_code}</span>
                </td>
                <td className="px-4 py-3 text-xs text-slate-400">
                  {formatCalendarDate(i.gate_target_date)}
                </td>
                <td className="px-4 py-3 text-right">
                  <button
                    onClick={() => markDone.mutate(i.id)}
                    disabled={markDone.isPending}
                    className={btnSm.secondary}
                  >
                    Mark done
                  </button>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}


interface MyForm {
  id: number;
  key: string;
  title: string;
  status: string;
  reason: string;
  project_id: number;
  project_name: string;
  updated_at: string;
}

/** Project LOP escalations that sit with me, on top of the page: my own
 *  escalated lines, and where I run the LOP (PM) every escalated line of the
 *  project and a missing weekly meeting. A row opens the project's LOP. A
 *  failed load shows nothing here (the LOP group below reports it). */
function LopEscalatedSection() {
  const { data } = useQuery({
    queryKey: lopOverviewKeys.myEscalations,
    queryFn: lopApi.myEscalations,
    refetchInterval: 60_000,
  });
  const rows = Array.isArray(data) ? data : [];
  if (rows.length === 0) return null;

  return (
    <section aria-labelledby="my-lop-escalated-heading" data-testid="lop-escalated-group">
      <h2 id="my-lop-escalated-heading" className="mb-2 flex items-center gap-2 text-sm font-semibold uppercase tracking-wide text-red-300">
        <AlertTriangle aria-hidden="true" size={14} />Escalated ({rows.length})
      </h2>
      <div className="bg-slate-800 border border-red-900/60 rounded-lg overflow-hidden">
        <table className="w-full text-sm">
          <thead>
            <tr className="border-b border-slate-700 bg-slate-900">
              <th className="text-left px-4 py-3 text-slate-400 font-medium">Project</th>
              <th className="text-left px-4 py-3 text-slate-400 font-medium">Line</th>
              <th className="text-left px-4 py-3 text-slate-400 font-medium">Responsible</th>
              <th className="text-left px-4 py-3 text-slate-400 font-medium">Why</th>
              <th className="text-left px-4 py-3 text-slate-400 font-medium">Due</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((e) => {
              const project = (
                <td className="px-4 py-3 align-top whitespace-nowrap">
                  <Link to={`/projects/${e.project_id}/lop`}
                    className="text-sky-400 hover:text-sky-300 underline underline-offset-2 tabular-nums">
                    {e.project_code}
                  </Link>
                </td>
              );
              if (e.kind === 'no_meeting') {
                return (
                  <tr key={`m-${e.project_id}`} data-testid="lop-escalated-row"
                    className="border-b border-slate-700 last:border-0 hover:bg-slate-700/30">
                    {project}
                    <td className="px-4 py-3 align-top text-slate-100">Hold the weekly LOP meeting</td>
                    <td className="px-4 py-3 align-top text-xs text-slate-300">{e.pm_name ?? 'no Project Manager named'}</td>
                    <td className="px-4 py-3 align-top text-xs text-red-300">no LOP meeting since {shortDay(e.since)}</td>
                    <td className="px-4 py-3 align-top text-xs text-slate-400">-</td>
                  </tr>
                );
              }
              const l = e.line;
              return (
                <tr key={`l-${l.id}`} data-testid="lop-escalated-row"
                  className="border-b border-slate-700 last:border-0 hover:bg-slate-700/30">
                  {project}
                  <td className="px-4 py-3 align-top text-slate-100">
                    {l.text ?? l.title}
                    {l.department_name && <span className="text-xs text-slate-500 ml-2">{l.department_name}</span>}
                  </td>
                  <td className="px-4 py-3 align-top text-xs text-slate-300">{e.own ? 'you' : (l.responsible_name ?? 'no name')}</td>
                  <td className="px-4 py-3 align-top text-xs text-red-300">{escalationReason(e)}</td>
                  <td className={`px-4 py-3 align-top text-xs tabular-nums whitespace-nowrap ${l.late ? 'text-red-300 font-medium' : 'text-slate-400'}`}>
                    {dueLabel(l)}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    </section>
  );
}

/** My open lines of every project LOP: late first, then by due date. A row
 *  opens the project's LOP page, where the line is updated; a failed load
 *  stays inside this group. */
function LopLinesSection() {
  const { data, isError, error } = useQuery({
    queryKey: lopOverviewKeys.mine,
    queryFn: lopApi.mine,
    refetchInterval: 60_000,
  });
  // my escalated lines come first in the group and carry a red tag
  const { data: esc } = useQuery({
    queryKey: lopOverviewKeys.myEscalations,
    queryFn: lopApi.myEscalations,
    refetchInterval: 60_000,
  });
  const escalated = new Set((Array.isArray(esc) ? esc : []).flatMap((e) => (e.kind === 'line' ? [e.line.id] : [])));
  const isEsc = (l: { id?: number | null }) => l.id != null && escalated.has(l.id);
  const lines = Array.isArray(data)
    ? [...data].sort((a, b) => Number(isEsc(b)) - Number(isEsc(a)) || lopByUrgency(a, b)) : [];
  if (!isError && lines.length === 0) return null;

  return (
    <section aria-labelledby="my-lop-heading">
      <h2 id="my-lop-heading" className="mb-2 flex items-center gap-2 text-sm font-semibold uppercase tracking-wide text-slate-300">
        <ListTodo aria-hidden="true" size={14} className="text-slate-400" />LOP{isError ? '' : ` (${lines.length})`}
      </h2>
      {isError ? (
        <p role="alert" className="rounded-lg border border-red-900/50 bg-slate-800 px-4 py-3 text-sm text-red-300">
          Your LOP lines could not be loaded: {lopErrorMessage(error, 'no answer from the server')}
        </p>
      ) : (
        <div className="bg-slate-800 border border-slate-700 rounded-lg overflow-hidden">
          <table className="w-full text-sm">
            <thead>
              <tr className="border-b border-slate-700 bg-slate-900">
                <th className="text-left px-4 py-3 text-slate-400 font-medium">Project</th>
                <th className="text-left px-4 py-3 text-slate-400 font-medium">Line</th>
                <th className="text-left px-4 py-3 text-slate-400 font-medium">Due</th>
                <th className="text-left px-4 py-3 text-slate-400 font-medium">Status</th>
              </tr>
            </thead>
            <tbody>
              {lines.map((l) => (
                <tr key={l.id ?? `${l.project_code}-${l.ref_key}`} data-testid="lop-task-row"
                  className="border-b border-slate-700 last:border-0 hover:bg-slate-700/30">
                  <td className="px-4 py-3 align-top whitespace-nowrap">
                    <Link to={`/projects/${l.project_id}/lop`}
                      className="text-sky-400 hover:text-sky-300 underline underline-offset-2 tabular-nums">
                      {l.project_code}
                    </Link>
                    {l.project_name && <span className="text-xs text-slate-500 ml-2">{l.project_name}</span>}
                  </td>
                  <td className="px-4 py-3 align-top text-slate-100">
                    <span data-testid="lop-task-text">{l.text ?? l.title}</span>
                    {pdbTopicUrl(l) && (
                      <a data-testid="lop-task-pdb" href={pdbTopicUrl(l) as string} target="_blank" rel="noreferrer"
                        title="Open this topic in PDB to work on it"
                        className="ml-2 text-xs text-violet-300 underline decoration-dotted underline-offset-2 hover:text-violet-200">
                        Open in PDB ↗
                      </a>
                    )}
                    {isEsc(l) && (
                      <span data-testid="lop-task-escalated"
                        className="ml-2 rounded bg-red-600 px-1.5 py-0.5 text-[11px] font-bold text-white">Escalated</span>
                    )}
                    {l.my_role === 'additional' && (
                      <span data-testid="lop-task-additional" title={`Main owner: ${l.responsible_name ?? 'no name'}`}
                        className="ml-2 rounded border border-slate-600 px-1.5 py-0.5 text-[11px] text-slate-300">additional owner</span>
                    )}
                    {l.department_name && <span className="text-xs text-slate-500 ml-2">{l.department_name}</span>}
                  </td>
                  <td className={`px-4 py-3 align-top text-xs tabular-nums whitespace-nowrap ${l.late ? 'text-red-300 font-medium' : 'text-slate-400'}`}>
                    {dueLabel(l)}
                  </td>
                  <td className="px-4 py-3 align-top text-xs text-slate-300">{STATUS_LABEL[l.status] ?? l.status}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}

function FormsSection() {
  const navigate = useNavigate();
  const [open, setOpen] = useState<number | null>(null);

  const { data: forms = [] } = useQuery({
    queryKey: ['my-forms'],
    queryFn: async () => (await client.get('/v1/forms/my-forms')).data as MyForm[],
    refetchInterval: 60_000,
  });

  if (forms.length === 0) return null;

  return (
    <div>
      <h2 className="mb-2 flex items-center gap-2 text-sm font-semibold uppercase tracking-wide text-slate-300">
        <FileText aria-hidden="true" size={14} className="text-slate-400" />SEP forms ({forms.length})
      </h2>
      <div className="bg-slate-800 border border-slate-700 rounded-lg overflow-hidden">
        <table className="w-full text-sm">
          <tbody>
            {forms.map((f) => (
              <tr key={f.id} className="border-b border-slate-700 last:border-0">
                <td className="px-4 py-3 text-slate-100">
                  <button onClick={() => setOpen(f.id)} className="hover:underline text-left">{f.title}</button>
                  <span className="text-xs text-slate-500 ml-2">{f.status}</span>
                </td>
                <td className="px-4 py-3">
                  <button
                    onClick={() => navigate(`/projects/${f.project_id}`)}
                    className="text-sky-400 hover:text-sky-300 underline underline-offset-2"
                  >
                    {f.project_name}
                  </button>
                </td>
                <td className="px-4 py-3 text-xs text-slate-400">{formatDate(f.updated_at)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {open !== null && <FormPanel key={open} instanceId={open} onClose={() => setOpen(null)} />}
    </div>
  );
}


// Kinds whose row may name its own tab (it wins over TASK_TAB).
// A3-01: a confirm item names its tab too (a check item is confirmed in its
// assessment bucket, a question on the scoping card)
const OWN_TAB_KINDS = new Set(['obtain_info', 'confirm_assumption'])

// Where each kind of change task is actually done, and how it reads in a list.
const TASK_TAB: Record<string, string> = {
  kickoff: '', hold_resume: '', scoping_wrapup: '?tab=scoping', plan_watch: '?tab=timing',
  impact_confirm: '?tab=impacted', customer_response: '',
  obtain_info: '?tab=scoping', close_question: '?tab=scoping',
  confirm_assumption: '?tab=scoping', ppap_decision: '?tab=scoping',
  customer_flip: '?tab=scoping',
  assessment_recheck: '?tab=assessments', index_decision: '?tab=assessments',
  index_deadline: '?tab=assessments', index_deadline_confirm: '?tab=assessments',
  need_by_tell: '', set_quote_deadline: '', pick_impacted: '?tab=impacted',
  send_rejection: '?tab=scoping',
  costing_input: '?tab=costing', estimate_low: '?tab=offer', price_open: '?tab=offer', estimate_check: '?tab=costing',
  create_quote: '?tab=commercial',
  // Stage 7 lives on the implementation tab: Logistics decides there, Sales
  // publishes from the same card.
  bank_build: '?tab=implementation',
  publish_plan: '?tab=implementation',
  // Stage 8 lives on the same tab: the department reports there, Sales
  // escalates from the same blocks.
  progress_report: '?tab=implementation',
  escalate_risk: '?tab=implementation',
  // Stage 9 shares the tab: the department confirms its checks there, and the
  // weight delta that sends Sales back to the quote is stated on the same panel.
  // The checks live on the Release tab (C3 fix).
  validation_check: '?tab=release',
  update_quote: '?tab=implementation',
  // C3: decisions and the run team's onward hop, on the overview's
  // why-blocked panel; the internal approval on the commercial tab.
  deviation_decision: '?tab=overview', sign_off: '?tab=overview',
  advance: '?tab=overview', internal_approval: '?tab=offer',
  // the routing change is decided on the assessments tab; a 'not feasible'
  // answer on the overview's why-blocked panel (override, reroute, reject)
  routing_deviation_decision: '?tab=assessments', not_feasible: '?tab=overview',
  // §6 [R3] scope change cards: the lead and Sales on the offer tab
  scope_change_decide: '?tab=offer', revise_offer: '?tab=offer', scope_change_tell: '?tab=offer',
  scope_change_question: '?tab=offer',
  start_at_risk_quality: '?tab=offer', start_at_risk_approve: '?tab=offer',
};

/** Where a task row leads: its tab, plus `task=<kind>` so the change opens
 *  with the task card ("Your part: ..., due ... Next: ..."). */
function taskLink(task: Pick<ChangeTask, 'kind' | 'change_id' | 'department_id' | 'target_tab' | 'deviation_id' | 'side'>): string {
  // C8: a question asked from an assessment names its own tab (the asking
  // department's bucket), the scoping tab only reads it there
  const tab = (OWN_TAB_KINDS.has(task.kind) && task.target_tab)
    ? `?tab=${task.target_tab}`
    : TASK_TAB[task.kind] ?? (task.target_tab ? `?tab=${task.target_tab}` : '');
  const params = new URLSearchParams(tab.replace(/^\?/, ''));
  params.set('task', task.kind);
  if (task.department_id != null) params.set('dept', String(task.department_id));
  // two overrides or both sign-off sides on one change: the card shows this one
  if (task.deviation_id != null) params.set('dev', String(task.deviation_id));
  if (task.side) params.set('side', task.side);
  return `/changes/${task.change_id}?${params.toString()}`;
}

// the backend's kickoff_missing words (and the older short keys)
const KICKOFF_ITEM: Record<string, string> = {
  description: 'kickoff.description', attachment: 'kickoff.attachment',
  'at least one attachment': 'kickoff.attachment', date: 'deadline.quote',
  'quote deadline': 'deadline.quote', 'change lead': 'kickoff.leadByPm',
  // §2 capture
  'customer file': 'next.item.customer_file', 'what is wrong today': 'next.item.problem',
  target: 'next.item.target', 'need-by date': 'next.item.need_by',
  'urgent reason': 'next.item.urgent_reason',
  'urgent reason and evidence': 'next.item.urgent_reason',
};

const kickoffHint = (missing?: string[], hint?: string | null): string => {
  const parts = (missing ?? []).map((m) => (KICKOFF_ITEM[m] ? t(KICKOFF_ITEM[m]) : m));
  // A6-04: the backend names who acts first ("Assign a lead, then hand over")
  if (hint) {
    return parts.length === 0 ? hint
      : `${hint}; ${t('tasks.hint.missingOnly').replace('{x}', parts.join(', '))}`;
  }
  return parts.length === 0
    ? t('tasks.hint.kickoffReady')
    : t('tasks.hint.kickoff').replace('{x}', parts.join(', '));
};

const taskHint = (task: ChangeTask): string | null => {
  switch (task.kind) {
    case 'assessment':
      // R5/R18: a consulted department owes no submit, only its check items
      return (task.checks_open ?? 0) > 0
        ? t('tasks.hint.checkItems').replace('{n}', String(task.checks_open))
          .replace('{x}', task.department_name ?? '')
        : null;
    case 'estimate_check':
    case 'estimate_low':
    case 'price_open':
    // A6-05: who owes the approved change's next step, named by the backend
    case 'plan_watch':
      // the backend's brief names the positions and the amount
      return task.hint ?? null;
    case 'kickoff':
      return kickoffHint(task.missing, task.hint);
    case 'hold_resume': {
      // Christoph 2026-11-02: the row names its review date
      const why = task.reason?.trim()
        ? t('tasks.hint.hold_resume').replace('{x}', task.reason.trim())
        : t('tasks.hint.hold_resumeNoReason');
      return task.hold_review_date
        ? `${why} · ${t('tasks.holdReview').replace('{d}', formatCalendarDate(task.hold_review_date))}`
        : why;
    }
    case 'scoping_wrapup': {
      // C33: "Not yet: waiting for 2 answers (Sales Thu, Process Fri)", then
      // what else holds proceed with its owner; "Ready: proceed" only when
      // nothing does (the backend's proceed_holds).
      if (task.open_questions != null && !task.has_decision) {
        const parts = [
          ...(task.open_questions > 0
            ? [t('tasks.hint.scopingWaiting').replace('{n}', String(task.open_questions))
              .replace('{x}', (task.waiting_on ?? []).join(', '))] : []),
          // A2-04: an answered question is its asker's to settle
          ...((task.answered_questions ?? 0) > 0
            ? [t('tasks.hint.scopingSettle').replace('{n}', String(task.answered_questions))
              .replace('{x}', (task.settle_by ?? []).join(', '))] : []),
          ...((task.holds ?? []).length > 0
            ? [t('tasks.hint.scopingHeld').replace('{x}', (task.holds ?? [])
              .map((h) => t(`proceed.hold.${h.key}`).replace('{who}', h.owner)).join(', '))] : []),
        ]
        return parts.length > 0 ? parts.join(' · ') : t('tasks.hint.scopingReady')
      }
      const open = [
        // null: no manual confirm (switch off), nothing to confirm.
        ...(task.impact_confirmed === false ? [t('tasks.hint.impactOpen')] : []),
        ...(task.has_decision ? [] : [t('tasks.hint.decisionOpen')]),
      ];
      return open.length > 0 ? open.join(', ') : t('tasks.hint.wrapup');
    }
    case 'impact_confirm':
      return t('tasks.hint.impact_confirm');
    case 'send_rejection':
      // Two steps, one row: write the letter, then confirm it went out.
      return task.has_letter
        ? t('tasks.hint.send_rejection_send') : t('tasks.hint.send_rejection_letter');
    case 'costing_input':
      return t('tasks.hint.costing_input');
    case 'create_quote':
      return t('tasks.hint.create_quote');
    case 'bank_build':
      return t('tasks.hint.bank_build');
    case 'publish_plan':
      return t('tasks.hint.publish_plan');
    case 'progress_report':
      return t('tasks.hint.progress_report');
    case 'escalate_risk':
      return t('tasks.hint.escalate_risk');
    case 'validation_check':
      // A5-02 / A5-04: the row names what it is (confirm limits, a
      // department with no member here)
      return task.reason?.trim() || t('tasks.hint.validation_check');
    case 'update_quote':
      return t('tasks.hint.update_quote');
    case 'deviation_decision':
      return task.reason?.trim() || t('tasks.hint.deviation_decision');
    case 'sign_off': {
      const base = task.offer_version != null
        ? t(task.supplement ? 'tasks.hint.sign_off_supp' : 'tasks.hint.sign_off_v').replace('{v}', String(task.offer_version))
        : t('tasks.hint.sign_off');
      if (task.side !== 'pm' || task.offer_total == null) return base;
      // §7 [R3]: the PM signs knowing the total, the margin move and the assumptions
      const fmt = (n: number) => `${n.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })} ${task.offer_currency ?? ''}`.trim();
      const assumedTail = task.assumed_open ? `; ${t('tasks.hint.assumedOpen').replace('{n}', String(task.assumed_open))}` : '';
      if (task.supplement && task.accepted_total != null) {
        // R37: a supplement is a delta: no margin on it, the total after it
        return `${base}: ${t('tasks.hint.supplementTotal').replace('{s}', fmt(task.offer_total))
          .replace('{t}', fmt(task.accepted_total))}${assumedTail}`;
      }
      const money = fmt(task.offer_total);
      const margin = task.margin_pct != null ? `, ${t('tasks.hint.margin').replace('{m}', task.margin_pct.toFixed(1))}` : '';
      const delta = task.margin_delta_pts != null && task.prev_version != null
        ? ` ${t('tasks.hint.marginDelta').replace('{d}', `${task.margin_delta_pts > 0 ? '+' : ''}${task.margin_delta_pts.toFixed(1)}`).replace('{v}', String(task.prev_version))}`
        : '';
      return `${base}: ${money}${margin}${delta}${assumedTail}`;
    }
    case 'internal_approval':
      return t('tasks.hint.internal_approval');
    case 'routing_deviation_decision':
      return t('tasks.hint.routing_deviation_decision');
    case 'not_feasible':
      return task.departments?.length
        ? t('tasks.hint.not_feasible').replace('{x}', task.departments.join(', '))
        : task.hint ?? null;
    case 'advance':
      return t('tasks.hint.advance').replace(
        '{x}', task.to_status ? (STATUS_LABELS[task.to_status] ?? humanize(task.to_status)) : '-');
    case 'obtain_info':
    case 'close_question': {
      // The question (or the answer to it) is the brief; when several are open,
      // say how many so the row does not read as a single job.
      const newest = task.reason?.trim() || t(`tasks.hint.${task.kind}`);
      return (task.question_count ?? 0) > 1
        ? `${t('tasks.hint.questionsOpen').replace('{n}', String(task.question_count))} ${newest}`
        : newest;
    }
    case 'customer_response':
      return task.supplement_version != null
        ? t('tasks.hint.supplement_response').replace('{v}', String(task.supplement_version))
        : t('tasks.hint.customer_response');
    case 'scope_change_decide':
      return t('tasks.hint.scope_change_decide').replace('{x}', task.reason ?? '');
    case 'revise_offer':
      return t(task.no_cost ? 'tasks.hint.revise_no_cost'
        : task.supplement ? 'tasks.hint.revise_supplement' : 'tasks.hint.revise_offer').replace('{x}', task.reason ?? '');
    case 'scope_change_question':
      return t('tasks.hint.scope_change_question').replace('{x}', task.reason ?? '');
    case 'scope_change_tell':
      return t('tasks.hint.scope_change_tell').replace('{x}', task.reason ?? '');
    case 'start_at_risk_quality':
    case 'start_at_risk_approve':
      return t(`tasks.hint.${task.kind}`).replace('{x}', task.reason ?? '');
    case 'costing_update':
      return task.scope_change_id != null
        ? t('tasks.hint.costing_update_scope').replace('{x}', task.reason ?? '')
        : task.reason ?? null;
    case 'confirm_assumption':
      return t('tasks.hint.confirm_assumption').replace('{x}', task.reason ?? '');
    case 'ppap_decision':
      return t('ppap.question');
    case 'customer_flip':
      return t('flip.title');
    case 'assessment_recheck':
      return task.reason ?? null;
    case 'index_decision':
      return t('tasks.kind.index_decision');
    case 'index_deadline':
    case 'index_deadline_confirm':
    case 'need_by_tell':
      return t(`tasks.kind.${task.kind}`);
    default:
      return null;
  }
};

/** The due cell: the same chip as the changes list ("in 5 d", "2 d overdue"),
 *  the date ("25 Sep 2026") under it; "-" when undated. The backend's overdue
 *  flag decides the color. C20: what the date runs against, "(quote deadline
 *  20 Oct)" or "(urgent)", and "Late" once due + 1 working day passed (the
 *  department and the lead see it then). */
function DueCell({ due, overdue, task }: {
  due: string | null; overdue: boolean;
  task?: Pick<ChangeTask, 'deadline_date' | 'deadline_kind' | 'urgent' | 'late' | 'escalation' | 'waits_on_customer'>;
}) {
  if (!due) return <span className="text-slate-500">-</span>;
  const note = task ? dueNote(task) : null;
  return (
    <span data-testid="task-due" className="inline-flex flex-col items-start gap-0.5">
      <span className="inline-flex items-center gap-1">
        <DeadlineChip date={due}
          state={task?.waits_on_customer ? 'waiting' : overdue ? 'overdue' : 'on_track'} />
        {task?.late && (
          <span data-testid="task-late" title={lateHint(task.escalation)}
            className="rounded bg-red-900/60 px-1.5 text-[11px] font-semibold text-red-200">
            {t('tasks.late')}
          </span>
        )}
      </span>
      <span className="text-[11px] tabular-nums text-slate-400">{formatCalendarDate(due)}</span>
      {note && <span data-testid="task-due-note" className="text-[11px] text-slate-500">{note}</span>}
    </span>
  );
}


const LetterChips = ({ letters }: { letters: string[] }) => (
  <span className="inline-flex gap-1 align-middle">
    {shownLetters(letters).map((l) => {
      const colors = rasicColors[l] ?? rasicColors['R'];
      return (
        <span key={l} data-testid="task-rasic"
          title={t(`rasic.${l}`)}
          className={`${colors.bg} ${colors.text} text-[11px] font-semibold px-1.5 py-px rounded`}>
          {l}
        </span>
      );
    })}
  </span>
);

type Row =
  | { source: 'change'; key: string; task: ChangeTask; overdue: boolean; due_date: string | null }
  | { source: 'workflow'; key: string; task: FoldedWorkflowTask; overdue: boolean; due_date: string | null };

/**
 * One list for everything owed: change tasks and workflow tasks, each job once
 * (R and A of the same department fold together), overdue first. The
 * department filter narrows the workflow rows; change tasks are always the
 * caller's own.
 */
function TaskList() {
  const navigate = useNavigate();
  const { data: departments = [], isLoading: loadingDepts } = useDepartments();
  const readOnlyViewer = useIsReadOnlyViewer();
  const [selectedDeptId, setSelectedDeptId] = useState<number>(0);
  const { data: wfTasks, isLoading: loadingWf } = useMyTasks(selectedDeptId);
  const { data: changeTasks, isLoading: loadingChange } = useQuery({
    queryKey: ['change-my-tasks'],
    queryFn: () => changesApi.myTasks(),
    refetchInterval: LIVE_REFETCH_MS,
  });
  const activeDepartments = departments.filter((d) => d.is_active);
  // Someone whose only open work is LOP lines has tasks: no "nothing to do" above them.
  const { data: lopLines } = useQuery({ queryKey: lopOverviewKeys.mine, queryFn: lopApi.mine, refetchInterval: 60_000 });
  const hasLopLines = selectedDeptId === 0 && Array.isArray(lopLines) && lopLines.length > 0;

  const allRows: Row[] = [
    ...foldChangeTasks(changeTasks).map((task): Row => ({
      source: 'change', key: `c-${task.kind}-${task.change_id}-${task.department_id ?? task.assessment_id ?? 0}`,
      task, overdue: task.overdue, due_date: task.due_date,
    })),
    ...foldWorkflowTasks(wfTasks).map((task): Row => ({
      source: 'workflow', key: `w-${task.task_id}`, task, overdue: task.overdue, due_date: task.due_date,
    })),
  ].sort((a, b) => mainFirst(
    { ...a, role: a.task.role }, { ...b, role: b.task.role }));
  // C3 "Needs you": decisions only this person gives, on top, by due.
  const needsYou = allRows.filter((r) => r.source === 'change' && r.task.needs_you && !isBackup(r.task))
    .sort((a, b) => (a.due_date ?? '9999').localeCompare(b.due_date ?? '9999'));
  const listed = allRows.filter((r) => !needsYou.includes(r));
  // Project team (spec §18): the header counts main rows, the same number as
  // the sidebar badge; backup rows are listed after them, muted.
  const backupCount = listed.filter((r) => isBackup(r.task)).length;
  const mainCount = listed.length - backupCount;
  // Christoph 2026-10-28: the muted support (backup) rows are hidden until
  // asked for; a late one is the backup's too and always shows.
  const [showSupport, setShowSupport] = useState(false);
  const rows = showSupport ? listed
    : listed.filter((r) => !isBackup(r.task) || ('late' in r.task && !!r.task.late));
  const hiddenSupport = listed.length - rows.length;
  const [showDone, setShowDone] = useState(false);
  const head = (
    <thead>
      <tr className="border-b border-slate-700 bg-slate-900">
        <th className="text-left px-4 py-3 text-slate-400 font-medium">{t('tasks.what')}</th>
        <th className="text-left px-4 py-3 text-slate-400 font-medium">{t('tasks.task')}</th>
        <th className="text-left px-4 py-3 text-slate-400 font-medium">{t('tasks.stage')}</th>
        <th className="text-left px-4 py-3 text-slate-400 font-medium">{t('tasks.due')}</th>
        <th className="px-4 py-3" />
      </tr>
    </thead>
  );

  return (
    <div className="space-y-6">
      {needsYou.length > 0 && (
        <section data-testid="needs-you">
          <h2 className="mb-2 text-sm font-semibold uppercase tracking-wide text-amber-300">
            {t('tasks.needsYou')} ({needsYou.length})
          </h2>
          <div className="bg-slate-800 border border-amber-700/50 rounded-lg overflow-x-auto">
            <table className="w-full text-sm">
              {head}
              <tbody>
                {needsYou.map((row) => row.source === 'change'
                  && <ChangeTaskRow key={row.key} task={row.task} navigate={navigate} />)}
              </tbody>
            </table>
          </div>
        </section>
      )}
    <div>
      <div className="flex flex-wrap items-end justify-between gap-3 mb-2">
        <h2 data-testid="task-list-title"
          className="text-sm font-semibold text-slate-300 uppercase tracking-wide">
          {t('tasks.openList')} ({mainCount})
          {backupCount > 0 && (
            <span data-testid="task-list-backup-count"
              className="ml-2 normal-case tracking-normal font-normal text-slate-500">
              {t('tasks.asBackup').replace('{n}', String(backupCount))}
            </span>
          )}
        </h2>
        <div className="flex flex-wrap items-center gap-4 text-xs text-slate-400">
          {(hiddenSupport > 0 || showSupport) && backupCount > 0 && (
            <label className="flex items-center gap-1.5" title={t('tasks.backupBadge').replace('{n}', String(backupCount))}>
              <input type="checkbox" data-testid="task-show-support" checked={showSupport}
                onChange={(e) => setShowSupport(e.target.checked)} />
              {t('tasks.showSupport').replace('{n}', String(backupCount))}
            </label>
          )}
          <label className="flex items-center gap-1.5" title={t('tasks.showDoneHint')}>
            <input type="checkbox" data-testid="task-show-done" checked={showDone}
              onChange={(e) => setShowDone(e.target.checked)} />
            {t('tasks.showDone')}
          </label>
        </div>
        <label className="flex items-center gap-2 text-xs text-slate-400">
          {t('tasks.deptFilter')}
          {loadingDepts ? (
            <span className="inline-block h-7 w-40 bg-slate-700 rounded animate-pulse" />
          ) : (
            <select
              data-testid="task-dept-filter"
              value={selectedDeptId}
              onChange={(e) => setSelectedDeptId(Number(e.target.value))}
              className="bg-slate-700 border border-slate-600 text-slate-100 rounded-md px-2 py-1 text-sm focus:outline-none focus:ring-2 focus:ring-blue-500"
            >
              <option value={0}>{t('tasks.myDepartments')}</option>
              {activeDepartments.map((d) => (
                <option key={d.id} value={d.id}>{d.name}</option>
              ))}
            </select>
          )}
        </label>
      </div>

      {(loadingWf || loadingChange) && allRows.length === 0 ? (
        <LoadingSkeleton count={4} />
      ) : rows.length === 0 ? (needsYou.length > 0 ? null : hasLopLines
        ? <p data-testid="task-list-empty-lop" className="text-sm text-slate-400">No change or workflow tasks. Your LOP lines are listed below.</p> :
        // esc P3-4: a read-only user (no department) is told why nothing comes.
        (readOnlyViewer && selectedDeptId === 0
          ? <EmptyState data-testid="task-list-empty" title={t('tasks.emptyViewer')}
              hint={<span data-testid="viewer-read-only-notice">{t('start.viewerOnly')}</span>} />
          : <EmptyState data-testid="task-list-empty"
              title={selectedDeptId === 0 ? t('tasks.emptyMine') : t('tasks.emptyDept')} />))
      : (
        <div className="bg-slate-800 border border-slate-700 rounded-lg overflow-x-auto">
          <table className="w-full text-sm">
            {head}
            <tbody>
              {rows.map((row) => (row.source === 'change'
                ? <ChangeTaskRow key={row.key} task={row.task} navigate={navigate} />
                : <WorkflowTaskRow key={row.key} task={row.task} navigate={navigate} />))}
            </tbody>
          </table>
        </div>
      )}
    </div>
    {showDone && <DoneList navigate={navigate} />}
    </div>
  );
}

/** My Tasks "Show done" (Christoph 2026-10-28): what I did on changes in the
 *  last 30 days, from the audit history, newest first. */
function DoneList({ navigate }: { navigate: ReturnType<typeof useNavigate> }) {
  const { data = [], isLoading } = useQuery({
    queryKey: ['change-my-done'],
    queryFn: () => changesApi.myDone(30),
  });
  return (
    <section data-testid="done-list">
      <h2 className="mb-2 text-sm font-semibold uppercase tracking-wide text-slate-400">
        {t('tasks.doneTitle')} ({data.length})
      </h2>
      {isLoading ? <LoadingSkeleton count={3} /> : data.length === 0 ? (
        <EmptyState data-testid="done-list-empty" title={t('tasks.doneEmpty')} />
      ) : (
        <div className="bg-slate-800/60 border border-slate-700 rounded-lg overflow-x-auto">
          <table className="w-full text-sm">
            <tbody>
              {data.map((r) => (
                <tr key={r.id} data-testid={`done-row-${r.id}`}
                  className="border-b border-slate-700/60 last:border-0 hover:bg-slate-700/30 cursor-pointer"
                  onClick={() => navigate(`/changes/${r.change_id}`)}>
                  <td className="px-4 py-2 whitespace-nowrap text-slate-500 tabular-nums">{formatDate(r.at)}</td>
                  <td className="px-4 py-2 whitespace-nowrap">
                    <span className="font-mono text-slate-300">{r.change_number}</span>
                    <span className="ml-2 text-slate-500">{r.title}</span>
                  </td>
                  <td className="px-4 py-2 text-slate-400">{r.description}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}

/** Mine rows carry a quiet tint; backup rows (spec §18) read muted. */
const rowClass = (task: { mine?: boolean; role?: string; late?: boolean }) =>
  `border-b border-slate-700 last:border-0 hover:bg-slate-700/30${
    task.mine ? ' bg-sky-950/30' : ''}${isBackup(task) && !task.late ? ' opacity-60' : ''}`;

/** The row's stage: the backend's label, else its stage key, else the change status. */
function taskStageLabel(task: Pick<ChangeTask, 'stage' | 'stage_label' | 'status'>): string {
  if (task.stage_label) return task.stage_label;
  const key = task.stage ?? task.status;
  if (!key) return '-';
  return STATUS_LABELS[key as keyof typeof STATUS_LABELS] ?? humanize(key);
}

function ChangeTaskRow({ task, navigate }: { task: ChangeTask; navigate: (to: string) => void }) {
  const hint = taskHint(task);
  const letters = task.rasic_letters ?? [];
  return (
    <tr data-testid="task-row" data-role={task.role ?? 'main'}
      className={rowClass(task)}>
      <td className="px-4 py-3 align-top">
        <span className="font-mono text-slate-100 whitespace-nowrap">{task.change_number}</span>
        <span className="block text-slate-200">{task.title}</span>
        {projectLabel(task.project_number, task.project_name) && (
          <span data-testid="task-project" className="block text-xs text-slate-400">
            {projectLabel(task.project_number, task.project_name)}
          </span>
        )}
      </td>
      <td className="px-4 py-3 align-top">
        {/* The department's task is mandatory: there is no accept step.
            A name appears once somebody has submitted. */}
        <span className="block">
          <span className="text-slate-200">{taskKindLabel(task.kind, task.kind_label)}</span>
          {letters.length > 0 && <span className="ml-2"><LetterChips letters={letters} /></span>}
          {(task.kind === 'assessment' || task.kind === 'costing_input') && task.owner_name && (
            // A6-10: named by routing or a hand-over until the first edit
            <span data-testid="task-owner" className="block text-xs text-slate-400">
              {t(task.owner_started === false ? 'tasks.assignedTo' : 'tasks.workingOn')
                .replace('{x}', task.owner_name)}
            </span>
          )}
          {isBackup(task) && <BackupChip mainName={task.main_name} className="ml-2" />}
          {task.covering_for && <CoveringChip name={task.covering_for} />}
          {hint && <span className="block text-xs text-slate-400">{hint}</span>}
          {task.kind === 'obtain_info' && task.asking_side && (
            <span data-testid="task-asking-side" className="block text-xs text-slate-500">
              {t('tasks.hint.askedBy').replace('{x}', task.asking_side)}
            </span>
          )}
          {/* a customer question: the mail text, ready to copy (spec §0 [R4]) */}
          {(task.kind === 'obtain_info' || task.kind === 'scope_change_question') && task.customer_copy && (
            <span className="mt-1 block">
              <CustomerCopy text={task.customer_copy} testId={`task-copy-${task.change_id}`} />
            </span>
          )}
        </span>
      </td>
      <td data-testid="task-stage" className="px-4 py-3 align-top text-slate-300 whitespace-nowrap">
        {taskStageLabel(task)}
      </td>
      <td className="px-4 py-3 align-top text-xs"><DueCell due={task.due_date} overdue={task.overdue} task={task} /></td>
      <td className="px-4 py-3 align-top text-right">
        <button
          type="button"
          onClick={() => navigate(taskLink(task))}
          className={btnSm.primary}
        >
          {task.kind === 'assessment' && !task.checks_open ? 'Assess' : t('tasks.open')}
        </button>
      </td>
    </tr>
  );
}

function WorkflowTaskRow({ task, navigate }: { task: FoldedWorkflowTask; navigate: (to: string) => void }) {
  return (
    <tr data-testid="task-row" data-role={task.role ?? 'main'}
      className={rowClass(task)}>
      <td className="px-4 py-3 align-top">
        {task.change_number && (
          <span data-testid="task-change-ref" className="block font-mono text-slate-100 whitespace-nowrap">
            {task.change_number}
            {task.change_title && <span className="ml-2 font-sans text-slate-300">{task.change_title}</span>}
          </span>
        )}
        <span className="font-mono text-slate-100 whitespace-nowrap">{task.part_number}</span>
        <span className="block text-slate-200">{task.part_name}</span>
        <span className="block text-xs text-slate-400">{t('tasks.revision')} {task.revision_name}</span>
      </td>
      <td className="px-4 py-3 align-top">
        <span className="text-slate-200">{task.step_name}</span>
        <span className="ml-2"><LetterChips letters={task.letters} /></span>
        {/* Mandatory too: a name appears once somebody has worked the row. */}
        {task.owner_id !== null && task.owner_name && (
          <span className="block text-xs text-slate-400">{task.owner_name}</span>
        )}
        <span className="block text-xs text-slate-500">{task.department_name}</span>
        {task.coordinated && task.hint && (
          <span data-testid="task-coordinated" className="block text-xs text-amber-300/90">{task.hint}</span>
        )}
        {isBackup(task) && <BackupChip mainName={task.main_name} className="mt-0.5" />}
        {task.covering_for && <CoveringChip name={task.covering_for} />}
      </td>
      <td className="px-4 py-3 align-top text-slate-300">
        <span className="whitespace-nowrap">{t('tasks.stageN').replace('{n}', String(task.stage_order))}</span>
        {task.stage_name && <span className="block text-xs text-slate-400">{task.stage_name}</span>}
      </td>
      <td className="px-4 py-3 align-top text-xs"><DueCell due={task.due_date} overdue={task.overdue} /></td>
      <td className="px-4 py-3 align-top text-right">
        <button
          type="button"
          onClick={() => navigate(task.change_id ? `/changes/${task.change_id}?tab=implementation` : `/projects/${task.project_id}`)}
          className={btnSm.secondary}
        >
          {task.change_id ? t('tasks.openChange') : t('tasks.viewPart')}
        </button>
      </td>
    </tr>
  );
}

/** The badge's number: every main row on this page, sections included. */
function MyTasksTotal() {
  const { total } = useMyTaskCounts();
  return (
    <span data-testid="my-tasks-total" className="text-slate-400 font-normal">({total})</span>
  );
}

export default function MyTasksPage() {
  return (
    <div className="p-6 space-y-6">
      <div>
        <h1 className="text-2xl font-semibold tracking-tight text-slate-100">
          My Tasks <MyTasksTotal />
        </h1>
        <p className="text-slate-400 text-sm mt-1">{t('tasks.subtitle')}</p>
      </div>

      <LopEscalatedSection />

      <EscalationsCard />

      <TaskList />

      {/* department managers only (migration 149): view only */}
      <LateInMyDepartments />
      <LopInMyDepartments />

      <IntakeSection />

      <CostSheetReviewTask />

      <SepItemsSection />

      <LopLinesSection />

      <FormsSection />

      <LessonActionsSection />
    </div>
  );
}
