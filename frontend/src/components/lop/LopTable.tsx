/**
 * The LOP table: open lines split into Blocking and Not blocking (Christoph
 * 2026-12-14: blocking = holds the next status step), each in its groups
 * (GROUP_ORDER), one inline editor open at a time. The PDB topics group opens
 * small: one line with the number of blocking topics (only those are counted,
 * the red number is the escalated blocking ones), what is not blocking and
 * how many template placeholders there are, and a Show button. Opened, it
 * lists Blocking, Not blocking (with "+ N more" when the server left topics
 * out) and the placeholders, which stay folded until asked for. A PDB that
 * cannot be reached is said even while the group is small, so a missing PDB
 * never looks like "no topics".
 */
import { Fragment, useState, type ReactNode } from 'react'
import type { TeamRow } from '../../api/lop'
import { BLOCKING_LABEL, GROUP_LABEL, groupLines, lineKey, splitBlocking } from '../../lib/lop'
import type { LopGroup, LopLine, PdbResponse } from '../../types/lop'
import LopLineEditor from './LopLineEditor'
import LopLineRow, { type RowContext } from './LopLineRow'
import type { TeamPerson } from './lopTeam'

export interface PdbGroupState {
  /** False when the view or a filter leaves PDB topics out. */
  show: boolean
  loading: boolean
  error: string | null
  data: PdbResponse | undefined
  onShowAll(): void
}

const GROUP_TONE: Partial<Record<LopGroup, string>> = {
  overdue: 'text-red-300',
  waiting_check: 'text-amber-300',
  stale: 'text-amber-200',
}

const PDB_OPEN_KEY = 'plm2.lop.pdbTopicsOpen'

function readPdbOpen(): boolean {
  try { return window.localStorage.getItem(PDB_OPEN_KEY) === '1' } catch { return false }
}

function pdbMessage(p: PdbGroupState): string | null {
  if (p.error) return `PDB cannot be reached: ${p.error}`
  if (p.loading || !p.data) return 'Reading PDB…'
  if (!p.data.available) return `PDB cannot be reached${p.data.reason ? `: ${p.data.reason}` : ''}. PDB topics are missing from this list.`
  if (p.data.status && p.data.status.tool_count === 0) return 'No tools in TWOS/PDB yet.'
  return null
}

const toggleCls = 'ml-2 rounded border border-slate-600 px-2 py-0.5 text-[11px] font-normal text-slate-200 hover:border-slate-400 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-sky-400'

export default function LopTable({ lines, ctx, team, people, teamError = null, canComment, pdb }: {
  lines: LopLine[]
  ctx: RowContext
  team: TeamRow[]
  people: TeamPerson[]
  teamError?: string | null
  canComment(line: LopLine): boolean
  pdb: PdbGroupState
}) {
  const [open, setOpen] = useState<number | null>(null)
  const [pdbOpen, setPdbOpen] = useState(readPdbOpen)
  const [placeholdersOpen, setPlaceholdersOpen] = useState(false)
  const togglePdb = () => setPdbOpen((v) => {
    try { window.localStorage.setItem(PDB_OPEN_KEY, v ? '0' : '1') } catch { /* private mode: not remembered */ }
    return !v
  })
  const columns = ctx.meeting ? 11 : 10

  const pdbRows = lines.filter((l) => l.group === 'pdb')
  const closedRows = lines.filter((l) => l.group === 'closed')
  const openRows = lines.filter((l) => l.group !== 'pdb' && l.group !== 'closed')
  // a pinned template placeholder is not blocking either
  const split = splitBlocking(openRows)
  const lopParts: { key: 'blocking' | 'not_blocking'; rows: LopLine[] }[] = [
    { key: 'blocking', rows: split.blocking },
    { key: 'not_blocking', rows: [...split.not_blocking, ...split.placeholder] },
  ]

  const pdbSplit = splitBlocking(groupLines(pdbRows).flatMap((g) => g.lines))
  const hidden = pdb.data?.available ? pdb.data.hidden ?? 0 : 0
  const counts = pdb.data?.available ? pdb.data.counts ?? null : null
  // placeholders that are not pinned: the server keeps them out of the default list
  const pinnedPlaceholders = lines.filter((l) => l.kind === 'pdb_topic' && l.pinned && l.placeholder && l.group !== 'closed').length
  const placeholderTotal = Math.max(pdbSplit.placeholder.length, (counts?.placeholder ?? 0) - pinnedPlaceholders)
  const placeholdersMissing = placeholderTotal > pdbSplit.placeholder.length
  const notBlockingTotal = pdbSplit.not_blocking.length + hidden
  const blockingTotal = pdbSplit.blocking.length
  const escalated = pdbSplit.blocking.filter((l) => l.escalated).length
  const message = pdb.show ? pdbMessage(pdb) : null
  const pdbAny = blockingTotal + notBlockingTotal + placeholderTotal
  const showPdb = pdb.show || pdbRows.length > 0

  const openPlaceholders = () => {
    setPlaceholdersOpen((v) => !v)
    if (!placeholdersOpen && placeholdersMissing) pdb.onShowAll()
  }

  const renderRows = (rows: LopLine[]) => rows.map((line) => (
    <Fragment key={lineKey(line)}>
      <LopLineRow line={line} ctx={ctx} expanded={open != null && open === line.id}
        onToggle={() => setOpen((o) => (o === line.id ? null : line.id))} />
      {open != null && open === line.id && (
        <tr>
          <td />
          <td colSpan={columns - 1} className="pb-2 pr-1">
            <LopLineEditor line={line} projectId={ctx.projectId} team={team} people={people} teamError={teamError} canComment={canComment(line)} />
          </td>
        </tr>
      )}
    </Fragment>
  ))

  const groupHeader = (g: LopGroup, n: number) => (
    <tr className="border-t border-slate-600">
      <td colSpan={columns} className={`pb-1 pt-3 text-xs font-semibold ${GROUP_TONE[g] ?? 'text-slate-200'}`}>
        {GROUP_LABEL[g]} ({n})
      </td>
    </tr>
  )

  const partHeader = (key: 'blocking' | 'not_blocking', n: number, testId: string) => (
    <tr className="border-t-2 border-slate-500" data-testid={testId}>
      <td colSpan={columns} className={`pb-0.5 pt-4 text-[13px] font-semibold uppercase tracking-wide ${key === 'blocking' ? 'text-red-200' : 'text-slate-300'}`}>
        {BLOCKING_LABEL[key]} ({n})
        <span className="ml-2 text-[11px] font-normal normal-case tracking-normal text-slate-400">
          {key === 'blocking' ? 'holds the next status step' : 'committed to a date, or set as not blocking by the PM'}
        </span>
      </td>
    </tr>
  )

  const subHeader = (label: string, n: number, testId: string, extra?: ReactNode) => (
    <tr data-testid={testId}>
      <td />
      <td colSpan={columns - 1} className="pb-0.5 pt-2 text-[11px] font-semibold text-slate-300">
        {label} ({n}){extra}
      </td>
    </tr>
  )

  const hasOpen = openRows.length > 0
  return (
    <table className="w-full border-collapse text-xs" data-testid="lop-table">
      <thead>
        <tr className="text-left text-[11px] text-slate-400">
          <th className="w-8"><span className="sr-only">Open</span></th>
          <th className="py-1 pr-2 font-medium">#</th>
          <th className="py-1 pr-3 font-medium">Task</th>
          <th className="py-1 pr-3 font-medium">Source</th>
          <th className="py-1 pr-3 font-medium">Department</th>
          <th className="py-1 pr-3 font-medium">Responsible</th>
          <th className="py-1 pr-3 font-medium">Due</th>
          <th className="py-1 pr-3 font-medium">Status</th>
          <th className="py-1 pr-3 font-medium">Last comment</th>
          {ctx.meeting && <th className="py-1 pr-3 font-medium">Meeting</th>}
          <th className="py-1 font-medium"><span className="sr-only">Actions</span></th>
        </tr>
      </thead>
      {hasOpen && lopParts.map(({ key, rows }) => (
        <Fragment key={key}>
          <tbody data-testid={`lop-part-${key}`}>
            {partHeader(key, rows.length, `lop-part-header-${key}`)}
            {rows.length === 0 && (
              <tr><td /><td colSpan={columns - 1} className="py-1.5 text-slate-500">
                {key === 'blocking' ? 'Nothing blocking.' : 'None.'}
              </td></tr>
            )}
          </tbody>
          {groupLines(rows).map(({ group, lines: gRows }) => (
            <tbody key={`${key}-${group}`} data-testid={`lop-group-${group}`}>
              {groupHeader(group, gRows.length)}
              {renderRows(gRows)}
            </tbody>
          ))}
        </Fragment>
      ))}
      {showPdb && (
        <tbody data-testid="lop-pdb-group">
          <tr className="border-t border-slate-600">
            <td colSpan={columns} className="pb-1 pt-3 text-xs font-semibold text-slate-200">
              {GROUP_LABEL.pdb}: {blockingTotal} blocking
              {escalated > 0 && <span data-testid="lop-pdb-escalated" className="ml-2 font-normal text-red-300">{escalated} escalated</span>}
              {(notBlockingTotal > 0 || placeholderTotal > 0) && (
                <span data-testid="lop-pdb-not-counted" className="ml-2 font-normal text-slate-400">
                  · {notBlockingTotal} not blocking · {placeholderTotal} {placeholderTotal === 1 ? 'placeholder' : 'placeholders'}
                </span>
              )}
              <span className="ml-2 font-normal text-slate-400">live from PDB{pdbOpen ? ' · escalated first, then oldest' : ''}</span>
              {pdbAny > 0 && (
                <button type="button" onClick={togglePdb} aria-expanded={pdbOpen} data-testid="lop-pdb-toggle" className={toggleCls}>
                  {pdbOpen ? 'Hide topics' : 'Show topics'}
                </button>
              )}
            </td>
          </tr>
          {pdbOpen && pdbAny > 0 && (
            <>
              {subHeader(BLOCKING_LABEL.blocking, blockingTotal, 'lop-pdb-sub-blocking')}
              {renderRows(pdbSplit.blocking)}
              {subHeader(BLOCKING_LABEL.not_blocking, notBlockingTotal, 'lop-pdb-sub-not_blocking')}
              {renderRows(pdbSplit.not_blocking)}
              {hidden > 0 && (
                <tr className="border-t border-slate-700/60">
                  <td />
                  <td colSpan={columns - 1} className="py-1.5 text-slate-400">
                    + {hidden} more
                    <button type="button" onClick={pdb.onShowAll}
                      className="ml-2 rounded border border-slate-600 px-2 py-0.5 text-[11px] text-slate-200 hover:border-slate-400">
                      show all
                    </button>
                  </td>
                </tr>
              )}
              {placeholderTotal > 0 && subHeader(BLOCKING_LABEL.placeholder, placeholderTotal, 'lop-pdb-sub-placeholder', (
                <>
                  <span className="ml-2 font-normal text-slate-400">never counted as open</span>
                  <button type="button" onClick={openPlaceholders} aria-expanded={placeholdersOpen}
                    data-testid="lop-pdb-placeholders-toggle" className={toggleCls}>
                    {placeholdersOpen ? 'Hide' : 'Show'}
                  </button>
                </>
              ))}
              {placeholdersOpen && renderRows(pdbSplit.placeholder)}
              {placeholdersOpen && placeholdersMissing && pdb.loading && (
                <tr><td /><td colSpan={columns - 1} className="py-1.5 text-slate-400">Reading PDB…</td></tr>
              )}
            </>
          )}
          {message ? (
            <tr><td /><td colSpan={columns - 1} className={`py-1.5 ${pdb.loading ? 'text-slate-400' : 'text-amber-300'}`}>{message}</td></tr>
          ) : pdb.show && pdbAny === 0 && (
            <tr>
              <td />
              <td colSpan={columns - 1} className="py-1.5 text-slate-400">
                {(pdb.data?.topics?.length ?? 0) > 0
                  ? 'No unpinned PDB topics: every open topic is pinned and listed above.'
                  : 'No open PDB topics on this project’s tools.'}
              </td>
            </tr>
          )}
        </tbody>
      )}
      {closedRows.length > 0 && (
        <tbody data-testid="lop-group-closed">
          {groupHeader('closed', closedRows.length)}
          {renderRows(closedRows)}
        </tbody>
      )}
      {lines.length === 0 && !showPdb && (
        <tbody><tr><td colSpan={columns} className="py-4 text-center text-slate-400">No lines in this view.</td></tr></tbody>
      )}
    </table>
  )
}
