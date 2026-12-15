/**
 * The project's live PDB status above the LOP, read from
 * GET /v1/lop/projects/{id}/pdb. It opens small: the tools per status step,
 * the open topics and how many tools that are not A/A have no sampling
 * planned. "Show tools" opens one row per tool with its next planned
 * sampling (red when a tool that is not A/A has none); the choice is kept
 * per browser. The topics count, and each tool's count, open the list of
 * what is open. PDB being down, a missing status or a project without tools
 * is said in words, never shown as an empty table.
 */
import { useMemo, useState, type ReactNode } from 'react'
import { useQuery } from '@tanstack/react-query'
import { ChevronDown, ChevronUp, Flag } from 'lucide-react'
import { lopApi, lopKeys } from '../../api/lop'
import Dialog from '../common/Dialog'
import { BLOCKING_LABEL, PDB_SCHEDULE_URL, awayLabel, escalationLabel, inHouse, notHereLabel, notBlockingReason, pdbToolUrl, pdbTopicUrl, samplingExempt, shortDay, splitBlocking } from '../../lib/lop'
import type { LopLine, PdbResponse, PdbTool, PdbTopicCounts } from '../../types/lop'
import RequestSamplingDialog from './RequestSamplingDialog'
import HandoverCell from './LopHandover'

const OPEN_KEY = 'plm2.lop.pdbBoxOpen'
const HIDE_AA_KEY = 'plm2.lop.pdbHideAA'
function readFlag(key: string): boolean {
  try { return window.localStorage.getItem(key) === '1' } catch { return false }
}
function writeFlag(key: string, v: boolean) {
  try { window.localStorage.setItem(key, v ? '1' : '0') } catch { /* private window: not kept */ }
}
const linkCls = 'underline decoration-dotted underline-offset-2'

/** Process and tool status both A: the tool needs no further sampling. */
const isAA = (t: PdbTool) => (t.ps ?? '').toUpperCase() === 'A' && (t.ts ?? '').toUpperCase() === 'A'
/** A tool that is not A/A and has no sampling on the calendar. */
const needsSampling = (t: PdbTool) => !isAA(t) && !t.next_sampling && !samplingExempt(t.handover)

const SORT_KEY = 'plm2.lop.pdbToolSort'
export type ToolSort = 'status' | 'tool'
/** C = 2, B = 1, A = 0; no letter yet (not started in PDB) counts as worst. */
const letterRank = (v?: string | null) => ({ A: 0, B: 1, C: 2 } as Record<string, number>)[(v ?? '').toUpperCase()] ?? 3
/** Worst first: C/C and no letters on top, then a missing sampling date, then more blocking topics; A/A last. */
export function sortTools<T extends PdbTool>(tools: T[], sort: ToolSort, blockingOf: (t: T) => number = () => 0): T[] {
  const byNo = (a: T, b: T) => a.tool_number.localeCompare(b.tool_number, undefined, { numeric: true })
  if (sort === 'tool') return [...tools].sort(byNo)
  return [...tools].sort((a, b) =>
    Number(isAA(a)) - Number(isAA(b))                       // A/A at the bottom
    || Number(!inHouse(a.status)) - Number(!inHouse(b.status)) // not here yet: below the tools we can work on
    || (letterRank(b.ps) + letterRank(b.ts)) - (letterRank(a.ps) + letterRank(a.ts))
    || Number(needsSampling(b)) - Number(needsSampling(a))
    || blockingOf(b) - blockingOf(a)
    || byNo(a, b))
}

const STEPS: { key: 'sampling' | 'qualifying' | 'technical_handover' | 'ready' | 'series'; label: string }[] = [
  { key: 'sampling', label: 'Sampling' },
  { key: 'qualifying', label: 'Qualifying' },
  { key: 'technical_handover', label: 'Technical handover' },
  { key: 'ready', label: 'Ready' },
  { key: 'series', label: 'Series' },
]

const LETTER_TONE: Record<string, string> = {
  A: 'bg-emerald-800/70 text-emerald-100',
  B: 'bg-amber-700/70 text-amber-50',
  C: 'bg-red-800/70 text-red-50',
}

function Letter({ value, label }: { value: string | null | undefined; label: string }) {
  if (!value) return <span className="text-slate-500">-</span>
  const tone = LETTER_TONE[value.toUpperCase()] ?? 'bg-slate-700 text-slate-200'
  return (
    <span title={`${label} ${value}`} className={`inline-flex h-5 min-w-5 items-center justify-center rounded px-1 text-[11px] font-semibold ${tone}`}>
      {value}
    </span>
  )
}

type Tone = 'plain' | 'warn' | 'bad'
const STEP_TONE: Record<Tone, string> = { plain: 'text-slate-100', warn: 'text-amber-300', bad: 'text-red-300' }

/** A number with its label; with onClick it is a button that opens the lines behind it. */
function Step({ n, label, testId, tone = 'plain', onClick, title }: {
  n: number; label: string; testId: string; tone?: Tone; onClick?: () => void; title?: string
}) {
  const box = 'min-w-[88px] flex-1 rounded border border-slate-700 bg-slate-900/40 px-2 py-1.5 text-left'
  const inner = (
    <>
      <div className={`text-base font-semibold tabular-nums ${STEP_TONE[tone]}`}>{n}</div>
      <div className="text-[11px] text-slate-400">{label}</div>
    </>
  )
  if (!onClick) return <div data-testid={testId} className={box}>{inner}</div>
  return (
    <button type="button" data-testid={testId} title={title} onClick={onClick}
      className={`${box} hover:border-sky-600 hover:bg-slate-900/70 focus-visible:outline focus-visible:outline-2 focus-visible:outline-sky-400`}>
      {inner}
    </button>
  )
}

/** The "Next sampling" cell: the booked slot, or in red that a tool that is
 *  not A/A has none (with the open wish's week, when there is one). */
function NextSampling({ tool, onRequest }: { tool: PdbTool; onRequest?: () => void }) {
  const s = tool.next_sampling
  if (s) {
    return (
      <span data-testid="pdb-next-sampling" className="whitespace-nowrap tabular-nums text-slate-200">
        {shortDay(s.start_date)}
        {s.machine && <span className="text-slate-400">{` · ${s.machine}`}</span>}
        {s.state !== 'confirmed' && <span className="ml-1.5 rounded bg-amber-900/50 px-1 text-[10px] text-amber-200">not confirmed</span>}
      </span>
    )
  }
  if (isAA(tool)) return <span className="text-slate-600">-</span>
  if (samplingExempt(tool.handover)) {
    return <span data-testid="pdb-next-sampling" className="whitespace-nowrap text-slate-400"
      title="The full handover is running: no new sampling date needed unless it is rejected">full handover running</span>
  }
  return (
    <span data-testid="pdb-next-sampling" className="flex items-center gap-2 whitespace-nowrap">
      <span className={inHouse(tool.status) ? 'font-medium text-red-300' : 'text-slate-500'}>
        {tool.sampling_requested_week ? `asked for wk of ${shortDay(tool.sampling_requested_week)}` : 'none planned'}
      </span>
      {!tool.sampling_requested_week && onRequest && (
        <button type="button" data-testid="pdb-request-sampling" onClick={onRequest}
          title="Tell PDB Scheduling that this tool needs a sampling slot"
          className="rounded border border-slate-600 px-1.5 text-[10px] font-medium text-slate-200 hover:border-red-400 hover:text-red-100">
          Flag
        </button>
      )}
      <a data-testid="pdb-book" href={PDB_SCHEDULE_URL} target="_blank" rel="noreferrer" title="Book a sampling slot in PDB"
        className={`text-[10px] text-violet-300 hover:text-violet-200 ${linkCls}`}>Book ↗</a>
    </span>
  )
}

function TopicRow({ t, withTool }: { t: LopLine; withTool: boolean }) {
  const [issue, ...rest] = (t.text ?? t.title ?? '').split('\n')
  const level = escalationLabel(t.escalation_level)
  const why = notBlockingReason(t)
  return (
    <tr data-testid="pdb-topic-row" className="border-t border-slate-700/60 align-top text-slate-200">
      {withTool && <td className="py-1.5 pr-3 font-medium tabular-nums">{t.tool_number}</td>}
      <td className="py-1.5 pr-3">
        {issue}
        {rest.length > 0 && <div className="text-xs text-slate-400">{rest.join(' ')}</div>}
        {t.pdb_handover_impact === 'fundamental' && <span className="mr-1.5 text-xs text-amber-300">blocks handover</span>}
        {why && <span className="mr-1.5 text-xs text-slate-400">{why}</span>}
      </td>
      <td className="py-1.5 pr-3 text-xs text-slate-300">{t.pdb_department ?? t.department_name ?? '-'}</td>
      <td className="py-1.5 pr-3 text-right text-xs tabular-nums whitespace-nowrap">
        {t.age_days != null ? `${t.age_days} d` : ''}
        {level && t.blocking && <span className={`ml-1.5 rounded px-1.5 text-[11px] ${t.escalated ? 'bg-red-900/50 text-red-200' : 'bg-amber-900/50 text-amber-200'}`}>{level}</span>}
      </td>
      <td className="py-1.5 text-xs">
        {t.pinned
          ? <span className="text-slate-200">{t.responsible_name ?? 'no name'}{t.due_date ? ` · ${shortDay(t.due_date)}` : ''}</span>
          : <span className="text-slate-500">not pinned</span>}
      </td>
      <td className="py-1.5 pl-3 text-right text-xs whitespace-nowrap">
        {pdbTopicUrl(t) && (
          <a data-testid="pdb-jump" href={pdbTopicUrl(t) as string} target="_blank" rel="noreferrer"
            className={`text-violet-300 hover:text-violet-200 ${linkCls}`}>Open in PDB ↗</a>
        )}
      </td>
    </tr>
  )
}

/** Blocking / not blocking / placeholder counts: the server's, else counted from the topics at hand. */
function topicCounts(pdb: PdbResponse): PdbTopicCounts {
  if (pdb.counts) return pdb.counts
  const p = splitBlocking(pdb.topics)
  return {
    blocking: p.blocking.length, not_blocking: p.not_blocking.length + (pdb.hidden ?? 0),
    placeholder: p.placeholder.length, escalated_blocking: p.blocking.filter((t) => t.escalated).length,
  }
}

type TopicSort = 'urgency' | 'age' | 'department' | 'tool'

/** What is open in PDB, for a quick look: escalated first, then oldest. For
 *  one tool or for the whole project. Reads every open topic when the box
 *  only holds the first ones. */
function TopicsDialog({ projectId, pdb, tool, onClose, unfold = false }: {
  projectId?: number; pdb: PdbResponse; tool: string | null; onClose: () => void
  /** Opened from "Not blocking": show the template placeholders unfolded. */
  unfold?: boolean
}) {
  const [showPlaceholders, setShowPlaceholders] = useState(unfold)
  // one tool, or the placeholders asked for: read every topic (the default list leaves placeholders out)
  const needAll = ((pdb.hidden ?? 0) > 0 || ((tool != null || showPlaceholders) && (pdb.counts?.placeholder ?? 0) > 0))
    && projectId != null
  const all = useQuery({
    queryKey: lopKeys.pdb(projectId ?? 0, true),
    queryFn: () => lopApi.pdb(projectId as number, true),
    enabled: needAll,
  })
  const source = needAll ? all.data?.topics : pdb.topics
  const [dept, setDept] = useState('')
  const [sort, setSort] = useState<TopicSort>('urgency')
  const ofTool = useMemo(() => (source ?? []).filter((t) => tool == null || t.tool_number === tool), [source, tool])
  const deptOf = (t: LopLine) => t.pdb_department ?? t.department_name ?? ''
  const departments = [...new Set(ofTool.map(deptOf).filter(Boolean))].sort()
  const rows = useMemo(() => {
    const kept = ofTool.filter((t) => !dept || deptOf(t) === dept)
    if (sort === 'urgency') return kept                      // as PDB sends: escalated first, then oldest
    const by: Record<Exclude<TopicSort, 'urgency'>, (a: LopLine, b: LopLine) => number> = {
      age: (a, b) => (b.age_days ?? -1) - (a.age_days ?? -1),
      department: (a, b) => deptOf(a).localeCompare(deptOf(b)) || (b.age_days ?? -1) - (a.age_days ?? -1),
      tool: (a, b) => (a.tool_number ?? '').localeCompare(b.tool_number ?? '') || (b.age_days ?? -1) - (a.age_days ?? -1),
    }
    return [...kept].sort(by[sort])
  }, [ofTool, dept, sort])
  const parts = splitBlocking(rows)
  // the default list leaves unpinned placeholders out: their number comes from the counts
  const placeholderCount = tool == null && !dept && !needAll ? (pdb.counts?.placeholder ?? 0) : 0
  return (
    <Dialog open onClose={onClose} size="xl" data-testid="pdb-topics-dialog"
      title={tool ? `Open PDB topics · tool ${tool}` : 'Open PDB topics'}
      description="Live from PDB. Topics are worked on in PDB: the link on each row opens it there.">
      {ofTool.length > 0 && (
        <div className="mb-2 flex flex-wrap items-center gap-3 text-xs text-slate-300">
          <label className="flex items-center gap-1.5">Department
            <select data-testid="pdb-topics-dept" value={dept} onChange={(e) => setDept(e.target.value)}
              className="rounded border border-slate-600 bg-slate-900 px-1.5 py-1 text-xs text-slate-100">
              <option value="">all</option>
              {departments.map((d) => <option key={d} value={d}>{d}</option>)}
            </select>
          </label>
          <label className="flex items-center gap-1.5">Sort by
            <select data-testid="pdb-topics-sort" value={sort} onChange={(e) => setSort(e.target.value as TopicSort)}
              className="rounded border border-slate-600 bg-slate-900 px-1.5 py-1 text-xs text-slate-100">
              <option value="urgency">escalated first, then oldest</option>
              <option value="age">oldest first</option>
              <option value="department">department</option>
              {tool == null && <option value="tool">tool</option>}
            </select>
          </label>
          <span className="text-slate-400">{rows.length} of {ofTool.length}</span>
        </div>
      )}
      {needAll && all.isLoading && !all.data ? (
        <p className="py-2 text-sm text-slate-400">Reading PDB…</p>
      ) : needAll && all.isError ? (
        <p role="alert" className="py-2 text-sm text-amber-300">The topics could not be read from PDB.</p>
      ) : rows.length === 0 && placeholderCount === 0 ? (
        <p className="py-2 text-sm text-slate-400">No open topics.</p>
      ) : (
        <table className="w-full text-sm">
          <thead>
            <tr className="text-left text-xs text-slate-400">
              {tool == null && <th className="py-1.5 pr-3 font-medium">Tool</th>}
              <th className="py-1.5 pr-3 font-medium">Topic</th>
              <th className="py-1.5 pr-3 font-medium">Department</th>
              <th className="py-1.5 pr-3 font-medium text-right">Open</th>
              <th className="py-1.5 pr-3 font-medium">Name and date</th>
              <th className="py-1.5 font-medium"><span className="sr-only">Open in PDB</span></th>
            </tr>
          </thead>
          {(['blocking', 'not_blocking', 'placeholder'] as const).map((part) => {
            const list = parts[part]
            const n = part === 'placeholder' ? Math.max(list.length, placeholderCount) : list.length
            if (part !== 'blocking' && n === 0) return null
            const folded = part === 'placeholder' && !showPlaceholders
            return (
              <tbody key={part} data-testid={`pdb-topics-part-${part}`}
                className={part === 'blocking'
                  ? 'bg-red-950/35 ring-1 ring-inset ring-red-900/70 [&>tr>td:first-child]:pl-2'
                  : 'text-slate-400 [&_td]:text-slate-400'}>
                <tr>
                  <td colSpan={tool == null ? 6 : 5} className={part === 'blocking'
                    ? 'pb-1.5 pt-2.5 text-sm font-semibold text-red-200'
                    : `pb-1 text-xs font-semibold text-slate-300 ${part === 'not_blocking' ? 'border-t-2 border-slate-500 pt-6' : 'pt-4'}`}>
                    {BLOCKING_LABEL[part]} ({n})
                    {part === 'blocking' && n > 0 && <span className="ml-2 text-xs font-normal normal-case tracking-normal text-red-300">these hold the next status step</span>}
                    {part === 'placeholder' && (
                      <button type="button" data-testid="pdb-topics-placeholders-toggle" aria-expanded={!folded}
                        onClick={() => setShowPlaceholders((v) => !v)}
                        className="ml-2 rounded border border-slate-600 px-2 py-0.5 text-[11px] font-normal text-slate-200 hover:border-slate-400">
                        {folded ? 'Show' : 'Hide'}
                      </button>
                    )}
                    {part === 'placeholder' && <span className="ml-2 font-normal text-slate-400">template lines nobody filled, never counted as open</span>}
                  </td>
                </tr>
                {part === 'blocking' && n === 0 && (
                  <tr><td colSpan={tool == null ? 6 : 5} className="py-1 text-xs text-slate-500">Nothing blocking.</td></tr>
                )}
                {!folded && list.map((t) => <TopicRow key={t.ref_key ?? t.id} t={t} withTool={tool == null} />)}
              </tbody>
            )
          })}
        </table>
      )}
    </Dialog>
  )
}

/** Per tool: its blocking topics only (the server always sends every blocking topic). */
function toolRows(tools: PdbTool[], topics: LopLine[]) {
  return tools.map((t) => {
    const mine = topics.filter((x) => x.tool_number === t.tool_number && x.blocking && !x.placeholder)
    const ages = mine.map((x) => x.age_days).filter((a): a is number => a != null)
    return {
      tool: t,
      blocking: mine.length,
      escalated: mine.filter((x) => x.escalated).length,
      oldest: ages.length ? Math.max(...ages) : null,
    }
  })
}

function Note({ children, tone = 'muted' }: { children: ReactNode; tone?: 'muted' | 'warn' }) {
  return <p className={`text-xs ${tone === 'warn' ? 'text-amber-300' : 'text-slate-400'}`}>{children}</p>
}

export default function PdbStatusBox({ pdb, loading = false, error = null, projectId, canRequest = false }: {
  pdb?: PdbResponse; loading?: boolean; error?: string | null
  /** The Project Manager may flag a tool without a sampling date (a request in PDB). */
  canRequest?: boolean
  /** Lets the topics list read every open topic when the box holds only the first ones. */
  projectId?: number
}) {
  const [open, setOpen] = useState(() => readFlag(OPEN_KEY))
  const [hideAA, setHideAA] = useState(() => readFlag(HIDE_AA_KEY))
  /** undefined: closed; null: all tools; else one tool number. */
  const [topicsOf, setTopicsOf] = useState<string | null | undefined>(undefined)
  const [unfold, setUnfold] = useState(false)
  const openTopics = (tool: string | null, showAll = false) => { setUnfold(showAll); setTopicsOf(tool) }
  const [requestFor, setRequestFor] = useState<PdbTool | null>(null)
  const toggle = () => setOpen((v) => { writeFlag(OPEN_KEY, !v); return !v })
  const toggleAA = () => setHideAA((v) => { writeFlag(HIDE_AA_KEY, !v); return !v })
  const [toolSort, setToolSortState] = useState<ToolSort>(() => {
    try { return window.localStorage.getItem(SORT_KEY) === 'tool' ? 'tool' : 'status' } catch { return 'status' }
  })
  const setToolSort = (v: ToolSort) => {
    setToolSortState(v)
    try { window.localStorage.setItem(SORT_KEY, v) } catch { /* private window: not kept */ }
  }
  let canExpand = false

  const body = () => {
    if (error) return <Note tone="warn">PDB cannot be reached: {error}</Note>
    if (loading || !pdb) return <Note>Reading PDB…</Note>
    if (!pdb.available) {
      return <Note tone="warn">PDB cannot be reached{pdb.reason ? `: ${pdb.reason}` : ''}. Tool status and PDB topics are missing here.</Note>
    }
    const c = topicCounts(pdb)
    const total = c.blocking + c.not_blocking + c.placeholder
    const escalated = c.escalated_blocking
    const topicsStep = (
      <Step
        testId="pdb-step-topics"
        n={c.blocking}
        tone={escalated > 0 ? 'warn' : 'plain'}
        label={`blocking ${c.blocking === 1 ? 'topic' : 'topics'}${escalated ? ` · ${escalated} escalated` : ''}`
          + (c.not_blocking + c.placeholder > 0 ? ` (+ ${c.not_blocking} not blocking, ${c.placeholder} placeholders)` : '')}
        onClick={total > 0 ? () => openTopics(null) : undefined}
        title="Show what is open: blocking, not blocking and template placeholders"
      />
    )
    const status = pdb.status
    if (!status) {
      return (
        <>
          <Note tone="warn">The PDB status could not be read{pdb.status_reason ? `: ${pdb.status_reason}` : ''}. The topics below are live.</Note>
          <div className="mt-2 flex flex-wrap gap-1.5">{topicsStep}</div>
        </>
      )
    }
    if (status.tool_count === 0 || status.tools.length === 0) return <Note>No tools in TWOS/PDB yet.</Note>
    canExpand = true
    const notAA = status.tools.filter((t) => !isAA(t)).length
    const unplanned = status.tools.filter(needsSampling).length
    const shown = hideAA ? status.tools.filter((t) => !isAA(t)) : status.tools
    const hiddenAA = status.tools.length - shown.length
    return (
      <>
        <div className="flex flex-wrap gap-1.5">
          <Step testId="pdb-step-tools" n={status.tool_count} label="tools in project" />
          {STEPS.map((s) => (
            <Step key={s.key} testId={`pdb-step-${s.key}`} n={status.funnel?.[s.key] ?? 0} label={s.label} />
          ))}
          {topicsStep}
          <Step testId="pdb-step-unplanned" n={unplanned} tone={unplanned > 0 ? 'bad' : 'plain'}
            label={`of ${notAA} not A/A without planned sampling`}
            onClick={open ? undefined : toggle} title="Show the tools" />
        </div>
        {open && (
        <>
        <div className="mt-2 flex items-center gap-3 text-[11px] text-slate-300">
          <label className="flex items-center gap-1.5">
            <input type="checkbox" data-testid="pdb-hide-aa" checked={hideAA} onChange={toggleAA} />
            Hide tools that are A/A
          </label>
          <span className="flex items-center gap-1" role="group" aria-label="Sort tools">
            Sort
            {(['status', 'tool'] as const).map((k) => (
              <button key={k} type="button" data-testid={`pdb-tool-sort-${k}`} aria-pressed={toolSort === k}
                onClick={() => setToolSort(k)}
                title={k === 'status' ? 'Worst first: C/C and missing sampling dates on top; tools not here yet and A/A at the bottom' : 'By tool number'}
                className={`rounded border px-1.5 py-0.5 ${toolSort === k ? 'border-sky-500 bg-sky-900/40 text-sky-100' : 'border-slate-600 text-slate-300 hover:bg-slate-700/50'}`}>
                {k === 'status' ? 'Status' : 'Tool no.'}
              </button>
            ))}
          </span>
          {hiddenAA > 0 && <span className="text-slate-400">{hiddenAA} hidden</span>}
        </div>
        {shown.length === 0 ? <Note>Every tool is A/A.</Note> : (
        <table className="mt-1 w-full table-fixed text-xs">
          <colgroup>
            <col className="w-[4.5rem]" /><col /><col className="w-[4.25rem]" />
            <col className="w-[5.75rem]" /><col className="w-[4.5rem]" /><col className="w-[3.5rem]" />
            <col className="w-[30%]" /><col className="w-[17rem]" />
          </colgroup>
          <thead>
            <tr className="border-b border-slate-700 text-left text-[11px] font-medium text-slate-400">
              <th scope="col" className="py-1.5 pr-2 font-medium">Tool</th>
              <th scope="col" className="py-1.5 pr-3 font-medium">Part</th>
              <th scope="col" className="py-1.5 pr-2 font-medium" title="Process status / tool status, as PDB stores them">PS / TS</th>
              <th scope="col" className="py-1.5 pr-3 text-right font-medium" title="Open PDB topics that hold the next status step (no placeholders, nothing committed to a date)">Blocking</th>
              <th scope="col" className="py-1.5 pr-3 text-right font-medium" title="Open PDB topics that do not hold the next status step: committed to a date, or template placeholders nobody filled">Not blocking</th>
              <th scope="col" className="py-1.5 pr-4 text-right font-medium" title="Age of the oldest blocking topic">Oldest</th>
              <th scope="col" className="py-1.5 pr-3 font-medium" title="From PDB: a running handover and who it waits on, or whether the next one may start and what blocks it">Handover</th>
              <th scope="col" className="py-1.5 font-medium">Next sampling</th>
            </tr>
          </thead>
          <tbody>
            {toolRows(sortTools(shown, toolSort, (t) => pdb.topics.filter((x) => x.tool_number === t.tool_number && x.blocking && !x.placeholder).length), pdb.topics).map(({ tool, blocking, escalated: esc, oldest }) => {
              const notBlocking = Math.max(0, (tool.open_topics ?? 0) - blocking)
              const here = inHouse(tool.status)
              return (
              <tr key={tool.tool_number} data-testid="pdb-tool-row" title="Click for what is open on this tool"
                onClick={(e) => {
                  if ((e.target as HTMLElement).closest('button, a, input, select, label')) return
                  if ((tool.open_topics ?? 0) > 0) openTopics(tool.tool_number, true)
                }}
                data-missing-sampling={needsSampling(tool) && here ? 'true' : undefined}
                className={`h-8 border-t border-slate-700/50 transition-colors hover:bg-sky-900/25 ${needsSampling(tool) && here ? 'bg-red-950/30' : ''} ${here ? 'text-slate-200' : 'text-slate-500'} ${(tool.open_topics ?? 0) > 0 ? 'cursor-pointer' : ''}`}>
                <td className="whitespace-nowrap py-1 pr-2 font-medium tabular-nums">
                  {needsSampling(tool) && here && (
                    <span title="Not A/A and no sampling planned" data-testid="pdb-tool-flag">
                      <Flag aria-hidden="true" size={11} className="mr-1 inline-block fill-red-400 text-red-400 align-[-1px]" />
                      <span className="sr-only">No sampling planned. </span>
                    </span>
                  )}
                  <a href={pdbToolUrl(tool.tool_number)} target="_blank" rel="noreferrer" title="Open the tool in PDB"
                    className={`hover:text-violet-200 ${linkCls}`}>{tool.tool_number}</a>
                </td>
                <td className="py-1 pr-3">
                  <div className="flex min-w-0 items-center gap-1.5">
                    <span className="truncate" title={tool.tool_name ?? ''}>{tool.tool_name ?? ''}</span>
                    {notHereLabel(tool.status) && (
                      <span data-testid="pdb-tool-not-here" title="Location from TWOS: the tool is not at KTX yet"
                        className="shrink-0 whitespace-nowrap rounded border border-slate-600 px-1 text-[10px] text-slate-400">{notHereLabel(tool.status)}</span>
                    )}
                    {awayLabel(tool) && (
                      <span data-testid="pdb-tool-away" title={`Ours, at an outside shop${tool.away_since ? ` since ${shortDay(tool.away_since)}` : ''} (TWOS)`}
                        className="shrink-0 whitespace-nowrap rounded border border-amber-700/80 px-1 text-[10px] text-amber-200">{awayLabel(tool)}</span>
                    )}
                  </div>
                </td>
                <td className="whitespace-nowrap py-1 pr-2">
                  <Letter value={tool.ps} label="Process status" /><span className="mx-0.5 text-slate-600">/</span><Letter value={tool.ts} label="Tool status" />
                </td>
                <td className="whitespace-nowrap py-1 pr-3 text-right tabular-nums">
                  {esc > 0 && <span className="mr-1.5 rounded bg-red-900/60 px-1 text-[10px] text-red-200" title={`${esc} escalated`}>{esc} esc.</span>}
                  {blocking > 0 ? (
                    <button type="button" data-testid="pdb-tool-topics" title="Show what is open on this tool"
                      onClick={() => openTopics(tool.tool_number)}
                      className="rounded px-1 font-semibold text-red-200 underline decoration-dotted underline-offset-2 hover:text-red-100">
                      {blocking}
                    </button>
                  ) : <span className="px-1 text-slate-600">0</span>}
                </td>
                <td data-testid="pdb-tool-not-blocking" className="whitespace-nowrap py-1 pr-3 text-right tabular-nums">
                  {notBlocking > 0 ? (
                    <button type="button" data-testid="pdb-tool-not-blocking-open" title="Show what is open but not blocking on this tool"
                      onClick={() => openTopics(tool.tool_number, true)}
                      className="rounded px-1 text-sky-300 underline decoration-dotted underline-offset-2 hover:text-sky-200">
                      {notBlocking}
                    </button>
                  ) : <span className="px-1 text-slate-600">0</span>}
                </td>
                <td className="whitespace-nowrap py-1 pr-4 text-right tabular-nums text-slate-300">{oldest != null ? `${oldest} d` : ''}</td>
                <td className="py-1 pr-3"><HandoverCell h={tool.handover} compact /></td>
                <td className="py-1"><NextSampling tool={tool}
                  onRequest={canRequest && projectId != null && here ? () => setRequestFor(tool) : undefined} /></td>
              </tr>
              )
            })}
          </tbody>
        </table>
        )}
        </>
        )}
      </>
    )
  }
  const content = body()
  return (
    <section data-testid="pdb-status-box" aria-label="PDB status" className="mb-3 rounded-md border border-violet-800/60 bg-violet-950/20 px-3 py-2">
      <h4 className="mb-1.5 flex items-center gap-2 text-xs font-semibold text-slate-200">
        PDB status
        <span className="rounded border border-violet-700/70 px-1.5 text-[10px] font-normal text-violet-200">live from PDB, edited there</span>
        {canExpand && (
          <button type="button" data-testid="pdb-box-toggle" aria-expanded={open} onClick={toggle}
            className="ml-auto inline-flex items-center gap-1 rounded border border-slate-600 px-2 py-0.5 text-[11px] font-normal text-slate-200 hover:bg-slate-700/60">
            {open ? <ChevronUp aria-hidden="true" size={12} /> : <ChevronDown aria-hidden="true" size={12} />}
            {open ? 'Hide tools' : 'Show tools'}
          </button>
        )}
      </h4>
      {content}
      {topicsOf !== undefined && pdb?.available && (
        <TopicsDialog projectId={projectId} pdb={pdb} tool={topicsOf} unfold={unfold} onClose={() => setTopicsOf(undefined)} />
      )}
      {requestFor && projectId != null && (
        <RequestSamplingDialog projectId={projectId} tool={requestFor} onClose={() => setRequestFor(null)} />
      )}
    </section>
  )
}
