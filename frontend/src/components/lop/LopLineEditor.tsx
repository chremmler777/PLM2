/**
 * The inline editor under a line. The PM sets title (PM tasks), department,
 * responsible, due date and next check, and moves the status; changing the
 * due date of a line that ever had one (set, cleared or moved) needs a
 * reason, a next-check date does not. The first date the PM sets on a default
 * (gate target) date is the baseline: "Confirm date" or a new date, no reason.
 * Team members
 * comment; everyone reads the history.
 */
import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { lopApi, lopKeys, type TeamRow } from '../../api/lop'
import { shortDay } from '../../lib/lop'
import { LOP_DETAILS_MAX, LOP_TITLE_MAX, type LinePatch, type LopHistoryItem, type LopLine } from '../../types/lop'
import { btnSm } from '../common/buttonStyles'
import { EquipmentPicker } from './LopEquipment'
import LopFiles from './LopFiles'
import { DefaultMarker, InlineError, OwnersPicker, PersonOptions, inputCls, labelCls } from './lopUi'
import type { TeamPerson } from './lopTeam'
import { useLopWrite } from './useLopWrite'

const FIELD_LABEL: Record<string, string> = {
  due_date: 'due date', next_check_date: 'next check', status: 'status', responsible: 'responsible',
  department: 'department', title: 'title', details: 'details', responsible_id: 'responsible',
  blocking: 'blocking',
}

function historyText(h: LopHistoryItem): string {
  if (h.type === 'comment') return h.text
  if (h.field === 'file') return h.new_value ? `file attached: ${h.new_value}` : `file removed: ${h.old_value ?? ''}`
  if (h.field === 'equipment') {
    return `equipment ${h.new_value ? `linked: ${h.new_value}` : `unlinked: ${h.old_value ?? ''}`}${h.reason ? ` (${h.reason})` : ''}`
  }
  if (h.field === 'additional_owner') {
    return `additional owner ${h.new_value ? `added: ${h.new_value}` : `removed: ${h.old_value ?? ''}`}${h.reason ? ` (${h.reason})` : ''}`
  }
  if (h.field === 'details') return `details ${h.old_value ? (h.new_value ? 'changed' : 'removed') : 'added'}${h.reason ? ` (${h.reason})` : ''}`
  const field = FIELD_LABEL[h.field] ?? h.field.replace(/_/g, ' ')
  const fmt = (v: string | null) => (v && /^\d{4}-\d{2}-\d{2}$/.test(v) ? shortDay(v) : v || 'none')
  return `${field}: ${fmt(h.old_value)} → ${fmt(h.new_value)}${h.reason ? ` (${h.reason})` : ''}`
}

function PmForm({ line, projectId, team, people, teamError }: {
  line: LopLine; projectId: number; team: TeamRow[]; people: TeamPerson[]; teamError: string | null
}) {
  const [title, setTitle] = useState(line.title ?? '')
  const [details, setDetails] = useState(line.details ?? '')
  const ownersBefore = (line.additional_owners ?? []).map((o) => o.id)
  const [owners, setOwners] = useState<number[]>(ownersBefore)
  const equipmentBefore = (line.equipment ?? []).map((e) => e.id)
  const [equipment, setEquipment] = useState<number[]>(equipmentBefore)
  const [dept, setDept] = useState(line.department_id != null ? String(line.department_id) : '')
  const [resp, setResp] = useState(line.responsible_id != null ? String(line.responsible_id) : '')
  const [due, setDue] = useState(line.due_date ?? '')
  const [check, setCheck] = useState(line.next_check_date ?? '')
  const [reason, setReason] = useState('')
  const patch = useLopWrite(projectId, (body: LinePatch) => lopApi.patchLine(line.id!, body))

  const body: LinePatch = {}
  if (line.kind === 'task' && title.trim() !== (line.title ?? '')) body.title = title.trim()
  if (details.trim() !== (line.details ?? '')) body.details = details.trim() || null
  if (dept !== (line.department_id != null ? String(line.department_id) : '')) body.department_id = dept ? Number(dept) : null
  if (resp !== (line.responsible_id != null ? String(line.responsible_id) : '')) {
    if (resp) body.responsible_id = Number(resp)
    else body.clear_responsible = true
  }
  const ownersNow = owners.filter((id) => String(id) !== resp)
  if (ownersNow.join(',') !== ownersBefore.join(',')) body.additional_owner_ids = ownersNow
  if ([...equipment].sort().join(',') !== [...equipmentBefore].sort().join(',')) body.equipment_ids = equipment
  if (due !== (line.due_date ?? '')) body.due_date = due || null
  if (check !== (line.next_check_date ?? '')) body.next_check_date = check || null
  // the server wants a reason once the line ever had a due date (first_due_date set),
  // except for the first date the PM sets on a default date
  const moving = 'due_date' in body && line.first_due_date != null && !line.due_is_default
  if (moving && reason.trim()) body.reason = reason.trim()
  const changed = Object.keys(body).filter((k) => k !== 'reason').length > 0
  const titleTooLong = line.kind === 'task' && title.trim().length > LOP_TITLE_MAX
  const detailsTooLong = details.trim().length > LOP_DETAILS_MAX
  const blocked = !changed || (moving && !reason.trim()) || (line.kind === 'task' && !title.trim())
    || titleTooLong || detailsTooLong

  const status = (s: LinePatch['status']) => patch.run({ status: s })
  return (
    <div className="flex flex-col gap-2">
      <div className="flex flex-wrap items-end gap-2">
        {line.kind === 'task' && (
          <label className={`${labelCls} min-w-[16rem] flex-1`}>Title
            <input className={inputCls} value={title} onChange={(e) => setTitle(e.target.value)} />
          </label>
        )}
        <label className={labelCls}>Department
          <select className={inputCls} value={dept} onChange={(e) => setDept(e.target.value)}>
            <option value="">none</option>
            {team.map((r) => <option key={r.department_id} value={r.department_id}>{r.department_name}</option>)}
          </select>
        </label>
        <label className={labelCls} title="The main owner: the line counts for this person and their department">Responsible
          <select className={inputCls} value={resp} onChange={(e) => setResp(e.target.value)}>
            <option value="">no name</option>
            <PersonOptions people={people} />
          </select>
        </label>
        <OwnersPicker testId={`lop-owners-${line.id}`} people={people} value={owners}
          mainId={resp ? Number(resp) : null} onChange={setOwners} />
        <label className={labelCls}>
          <span>Due date{line.due_is_default && <DefaultMarker testId="default-due-editor" title="Gate target date, not yet set by the PM" />}</span>
          <input type="date" className={inputCls} value={due} onChange={(e) => setDue(e.target.value)} />
        </label>
        {line.due_is_default && line.due_date && (
          <button type="button" className={btnSm.ghost} disabled={patch.pending}
            onClick={() => patch.run({ due_date: line.due_date })}>Confirm date</button>
        )}
        <label className={labelCls}>Next check
          <input type="date" className={inputCls} value={check} onChange={(e) => setCheck(e.target.value)} />
        </label>
        {moving && (
          <label className={`${labelCls} min-w-[14rem] flex-1`}>Reason for moving the date
            <input className={inputCls} value={reason} required maxLength={200}
              placeholder="Why the date moves" onChange={(e) => setReason(e.target.value)} />
          </label>
        )}
        <button type="button" className={btnSm.primary} disabled={blocked || patch.pending} onClick={() => patch.run(body)}>Save</button>
      </div>
      {titleTooLong && (
        <InlineError>
          The title is too long: {title.trim().length} of {LOP_TITLE_MAX} characters. Keep it to one line and put the rest into Details.
        </InlineError>
      )}
      <EquipmentPicker testId={`lop-equipment-${line.id}`} projectId={projectId} value={equipment} onChange={setEquipment} />
      <label className={labelCls}>Details
        <textarea rows={Math.min(10, Math.max(3, details.split('\n').length + 1))} className={`${inputCls} h-auto py-1`}
          value={details} aria-invalid={detailsTooLong} placeholder="Goal, steps, when it is done"
          onChange={(e) => setDetails(e.target.value)} />
      </label>
      {detailsTooLong && (
        <InlineError>
          The details are too long: {details.trim().length} of {LOP_DETAILS_MAX} characters. Attach the rest as a file.
        </InlineError>
      )}
      <div className="flex flex-wrap items-center gap-1.5">
        {line.kind === 'pdb_topic' ? (
          <span data-testid={`lop-blocking-${line.id}`} className="mr-2 text-[11px] text-slate-400">
            {line.placeholder ? 'Template placeholder in PDB: not blocking.'
              : line.blocking ? 'Blocking (PDB): open and not committed to a date.' : 'Not blocking (PDB): committed to a date.'}
            {' '}Set in PDB.
          </span>
        ) : (
          <button type="button" data-testid={`lop-blocking-${line.id}`} aria-pressed={!!line.blocking}
            title="Blocking = this point holds the next status step"
            disabled={patch.pending || line.status === 'closed'}
            onClick={() => patch.run({ blocking: !line.blocking })}
            className={`mr-2 rounded border px-2 py-0.5 text-[11px] ${line.blocking
              ? 'border-red-500/70 bg-red-900/40 text-red-100'
              : 'border-slate-600 text-slate-300 hover:border-slate-400'}`}>
            {line.blocking ? 'Blocking: yes (switch to no)' : 'Blocking: no (switch to yes)'}
          </button>
        )}
        {(line.status === 'new' || line.status === 'open') && (
          <button type="button" className={btnSm.ghost} disabled={patch.pending} onClick={() => status('in_work')}>Mark in work</button>
        )}
        {line.kind === 'pdb_topic' ? (
          <span className="text-[11px] text-slate-400">A pinned topic is closed in PDB and closes here by itself.</span>
        ) : line.status === 'closed' ? (
          <button type="button" className={btnSm.ghost} disabled={patch.pending} onClick={() => status('open')}>Reopen</button>
        ) : (
          <button type="button" className={btnSm.secondary} disabled={patch.pending} onClick={() => status('closed')}>Close line</button>
        )}
      </div>
      {teamError && <InlineError>{teamError}</InlineError>}
      <InlineError>{patch.error}</InlineError>
    </div>
  )
}

function Comments({ line, projectId, canComment }: { line: LopLine; projectId: number; canComment: boolean }) {
  const [text, setText] = useState('')
  const history = useQuery({ queryKey: lopKeys.history(projectId, line.id!), queryFn: () => lopApi.history(line.id!) })
  const add = useLopWrite(projectId, (t: string) => lopApi.comment(line.id!, t), { onDone: () => setText(''), refreshPdb: false })
  return (
    <div className="flex flex-col gap-1.5">
      {canComment && (
        <div className="flex items-end gap-2">
          <label className={`${labelCls} flex-1`}>Comment
            <textarea rows={2} className={`${inputCls} h-auto py-1`} value={text} onChange={(e) => setText(e.target.value)} />
          </label>
          <button type="button" className={btnSm.secondary} disabled={!text.trim() || add.pending}
            onClick={() => add.run(text.trim())}>Add comment</button>
        </div>
      )}
      <InlineError>{add.error}</InlineError>
      {history.isError && <InlineError>The history could not be loaded.</InlineError>}
      {Array.isArray(history.data) && history.data.length > 0 && (
        <ol className="flex flex-col gap-0.5 text-[11px] text-slate-400" aria-label="History">
          {history.data.map((h) => (
            <li key={`${h.type}-${h.id}`}>
              <span className="text-slate-500">{shortDay(h.created_at)} · {h.user_name ?? 'system'}: </span>
              <span className={h.type === 'comment' ? 'text-slate-200' : ''}>{historyText(h)}</span>
            </li>
          ))}
        </ol>
      )}
    </div>
  )
}

export default function LopLineEditor({ line, projectId, team, people, teamError = null, canComment }: {
  line: LopLine; projectId: number; team: TeamRow[]; people: TeamPerson[]; teamError?: string | null; canComment: boolean
}) {
  if (line.id == null) return null
  return (
    <div data-testid={`lop-editor-${line.id}`} className="flex flex-col gap-3 rounded-md border border-slate-700 bg-slate-900/50 p-2.5">
      {line.can_manage && line.source_closed && (
        <p className="text-[11px] text-slate-400">Its source is closed; the line follows it.</p>
      )}
      {line.can_manage && <PmForm key={`${line.id}-${line.last_update_at}`} line={line} projectId={projectId} team={team} people={people} teamError={teamError} />}
      {!line.can_manage && line.details && (
        <div data-testid={`lop-details-${line.id}`}>
          <span className="text-[11px] text-slate-400">Details</span>
          <p className="whitespace-pre-wrap text-xs text-slate-200">{line.details}</p>
        </div>
      )}
      <LopFiles line={line} projectId={projectId} canAttach={canComment} />
      <Comments line={line} projectId={projectId} canComment={canComment} />
    </div>
  )
}
