/**
 * Quick look at one LOP line: a click anywhere on the row (not on a button or
 * link) opens it. Read-only; editing stays in the row's editor (the chevron).
 */
import type { ReactNode } from 'react'
import { Paperclip } from 'lucide-react'
import Dialog from '../common/Dialog'
import { STATUS_LABEL, dueLabel, escalationLabel, notBlockingReason, pdbTopicUrl, shortDay, sourceLabel } from '../../lib/lop'
import type { LopLine } from '../../types/lop'

function Row({ label, children }: { label: string; children: ReactNode }) {
  if (children == null || children === '' || children === false) return null
  return (
    <div className="grid grid-cols-[9rem_1fr] gap-2 border-t border-slate-700/50 py-1.5 text-sm">
      <dt className="text-slate-400">{label}</dt>
      <dd className="min-w-0 whitespace-pre-line text-slate-100">{children}</dd>
    </div>
  )
}

/** Blocking / not blocking / template, in words. */
function blockingText(line: LopLine): string {
  if (line.placeholder) return 'Template placeholder: never blocking, never counted'
  if (line.blocking) return 'Blocking: holds the next status step'
  return notBlockingReason(line) ? `Not blocking (${notBlockingReason(line)})` : 'Not blocking'
}

export default function LopLineOverview({ line, onClose }: { line: LopLine; onClose: () => void }) {
  const [first, ...rest] = (line.text ?? line.title ?? '').split('\n')
  const more = rest.join('\n').trim()
  const pdb = pdbTopicUrl(line)
  const unpinned = line.kind === 'pdb_topic' && !line.pinned
  const owners = (line.additional_owners ?? []).map((o) => o.name ?? 'unknown').join(', ')
  const esc = escalationLabel(line.escalation_level)
  return (
    <Dialog open onClose={onClose} size="lg" data-testid="lop-line-overview"
      title={<>{line.id != null && <span className="mr-2 tabular-nums text-slate-400">#{line.id}</span>}
        {line.tool_number && <span className="tabular-nums">{line.tool_number} · </span>}{first}</>}
      description={sourceLabel(line)}>
      <dl>
        <Row label="More">{more}</Row>
        <Row label="Details">{line.details}</Row>
        <Row label="Blocking">{blockingText(line)}</Row>
        <Row label="Status">{STATUS_LABEL[line.status]}</Row>
        <Row label="Department">{line.department_name ?? line.pdb_department ?? ''}</Row>
        <Row label="Responsible">{unpinned ? 'department only' : (line.responsible_name ?? 'no name')}</Row>
        <Row label="Also owners">{owners}</Row>
        {unpinned ? (
          <Row label="Open since">{[esc, line.age_days != null ? `${line.age_days} days` : null].filter(Boolean).join(' · ')}</Row>
        ) : (
          <>
            <Row label="Due">{line.due_date ? dueLabel(line) : ''}</Row>
            <Row label="Next check">{line.next_check_date ? shortDay(line.next_check_date) : ''}</Row>
          </>
        )}
        <Row label="Committed until">{line.committed_until ? shortDay(line.committed_until) : ''}</Row>
        <Row label="Last comment">{line.last_comment?.text}</Row>
        <Row label="Files">{line.file_count ? (
          <span className="inline-flex items-center gap-1"><Paperclip size={12} aria-hidden="true" />{line.file_count} attached: open the line to see them</span>
        ) : ''}</Row>
      </dl>
      {pdb && (
        <p className="mt-3 text-sm">
          <a href={pdb} target="_blank" rel="noreferrer"
            className="text-violet-300 underline decoration-dotted underline-offset-2 hover:text-violet-200">Open in PDB ↗</a>
        </p>
      )}
    </Dialog>
  )
}
