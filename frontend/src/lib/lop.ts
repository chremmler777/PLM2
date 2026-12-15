/**
 * Project LOP: grouping and plain-English labels for the list the PM walks
 * through in the weekly meeting. The server decides each line's group
 * (lop_rules.group_of); here they are ordered and labelled.
 */
import type { LopEscalation, LopEscalationReason, LopGroup, LopKind, LopLine, LopStatus, MeetingMark } from '../types/lop'
import { MONTHS } from './format'

export const GROUP_ORDER: LopGroup[] = [
  'overdue', 'due_this_week', 'waiting_check', 'new', 'stale', 'other', 'pdb', 'closed',
]

export const DEFAULT_STALE_DAYS = 14

export function staleLabel(days?: number | null): string {
  return `No update for ${days ?? DEFAULT_STALE_DAYS} days`
}

export const GROUP_LABEL: Record<LopGroup, string> = {
  overdue: 'Overdue',
  due_this_week: 'Due this week',
  waiting_check: 'Done, waiting for PM check',
  new: 'New since last meeting',
  stale: staleLabel(),
  other: 'Other open',
  pdb: 'PDB topics',
  closed: 'Closed',
}

/** Escalated first, then the oldest; a topic without an age goes last. */
function pdbOrder(a: LopLine, b: LopLine): number {
  if (!!a.escalated !== !!b.escalated) return a.escalated ? -1 : 1
  const aa = a.age_days ?? -1
  const bb = b.age_days ?? -1
  return bb - aa
}

export function groupLines(lines: LopLine[]): { group: LopGroup; lines: LopLine[] }[] {
  const buckets = new Map<LopGroup, LopLine[]>()
  for (const line of lines) {
    const list = buckets.get(line.group) ?? []
    list.push(line)
    buckets.set(line.group, list)
  }
  return GROUP_ORDER
    .filter((g) => (buckets.get(g)?.length ?? 0) > 0)
    .map((g) => {
      const list = buckets.get(g)!
      return { group: g, lines: g === 'pdb' ? [...list].sort(pdbOrder) : list }
    })
}

/** "Nov 3" from an ISO day, never shifted by the time zone. */
export function shortDay(iso: string | null | undefined): string {
  if (!iso) return ''
  const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(iso)
  if (!m) return iso
  return `${MONTHS[Number(m[2]) - 1]} ${Number(m[3])}`
}

/** "Nov 3 · 8 d late", "Nov 14" or "not set". */
export function dueLabel(line: Pick<LopLine, 'due_date' | 'days_late' | 'late'>): string {
  if (!line.due_date) return 'not set'
  const day = shortDay(line.due_date)
  return line.days_late > 0 ? `${day} · ${line.days_late} d late` : day
}

/** Where a line comes from, in words: "SEP K0/RG1 · item 17", "SEP risk", "PDB topic", "PM task". */
export function sourceLabel(line: Pick<LopLine, 'kind' | 'source_label'>): string {
  if (line.kind === 'task') return 'PM task'
  if (line.kind === 'pdb_topic') return 'PDB topic'
  if (line.kind === 'risk') return 'SEP risk'
  return line.source_label.replace(/ item /, ' · item ')
}

const SOURCE_TONE: Record<LopKind, string> = {
  sep_item: 'border-sky-700/70 bg-sky-900/30 text-sky-200',
  risk: 'border-amber-700/70 bg-amber-900/25 text-amber-200',
  task: 'border-slate-600 bg-slate-800 text-slate-300',
  pdb_topic: 'border-violet-700/70 bg-violet-900/30 text-violet-200',
}

/** Tailwind classes for the source tag of a line. */
export function sourceTone(kind: LopKind): string {
  return SOURCE_TONE[kind] ?? SOURCE_TONE.task
}

export const STATUS_LABEL: Record<LopStatus, string> = {
  new: 'New',
  open: 'Open',
  in_work: 'In work',
  done_check: 'Done, please check',
  closed: 'Closed',
}

export const MARK_LABEL: Record<MeetingMark, string> = {
  updated: 'updated',
  moved: 'moved',
  escalated: 'escalated',
  none: 'not touched',
}

/** PDB's escalation level (0 none, 1 warning, 2 escalated, 3 critical) in words; null for none. */
export function escalationLabel(level: number | null | undefined): string | null {
  if (level === 1) return 'warning'
  if (level === 2) return 'escalated'
  if (level != null && level >= 3) return 'critical'
  return null
}

/** Stable React key: unpinned PDB topics have no line id yet. */
export function lineKey(line: LopLine): string {
  return line.id != null ? String(line.id) : `pdb-${line.ref_key}`
}

const LIVE_FIELDS = [
  'text', 'tool_number', 'age_days', 'escalation_level', 'escalated', 'committed_until',
  'last_log_at', 'handover_impact', 'pdb_department', 'pdb_live',
  'blocking', 'placeholder', 'pdb_handover_impact',
] as const

/**
 * Pinned PDB topics are lines of the project list (always there, snapshot
 * text). When PDB answered, its live fields are merged onto the pinned line
 * by ref_key; only the unpinned topics are added as rows of their own.
 */
export function withLiveTopics(lines: LopLine[], topics: LopLine[] | null | undefined): LopLine[] {
  if (!topics) return lines
  const live = new Map(topics.filter((t) => t.id != null).map((t) => [t.ref_key, t]))
  const merged = lines.map((l) => {
    const t = l.kind === 'pdb_topic' ? live.get(l.ref_key) : undefined
    if (!t) return l
    const out = { ...l } as Record<string, unknown>
    for (const f of LIVE_FIELDS) out[f] = t[f]
    return out as unknown as LopLine
  })
  return [...merged, ...topics.filter((t) => t.id == null)]
}

const REASON_TEXT: Record<LopEscalationReason, string> = {
  hand: 'escalated by the PM in the last meeting',
  late: 'late at two meetings in a row',
  stale: 'no update at two meetings in a row',
  late_or_stale: 'late or without update at two meetings in a row',
}

/** Why a line is escalated. The server says why (LopMeetings.escalations);
 *  `since` is that meeting's day. */
export function escalationReason(e: Extract<LopEscalation, { kind: 'line' }>): string {
  const day = shortDay(e.since)
  if (e.reason === 'hand') return `${REASON_TEXT.hand} (${day})`
  return `${REASON_TEXT[e.reason] ?? 'escalated'} since ${day}`
}

// ---- jumps into PDB (same host, its own app under /pdb) ----
/** Where sampling slots are booked. */
export const PDB_SCHEDULE_URL = '/pdb/schedule'

/** The tool's page in PDB. */
export function pdbToolUrl(toolNumber: string): string {
  return `/pdb/tools/${encodeURIComponent(toolNumber)}`
}

/** The topic, opened on its tool's page in PDB (ToolView reads ?topic=);
 *  PDB's task list when the tool is not known. Null for anything else. */
export function pdbTopicUrl(line: Pick<LopLine, 'kind' | 'ref_key' | 'tool_number'>): string | null {
  if (line.kind !== 'pdb_topic' || !line.ref_key) return null
  if (!line.tool_number) return '/pdb/tasks'
  return `${pdbToolUrl(line.tool_number)}?topic=${encodeURIComponent(line.ref_key)}`
}

// ---- blocking / not blocking / template placeholders (Christoph 2026-12-14) ----
export type BlockingKind = 'blocking' | 'not_blocking' | 'placeholder'

/** Which part of the LOP a line or PDB topic sits in. A placeholder (a PDB
 *  template line nobody filled) is never blocking; older servers send no
 *  flag: a LOP line then counts as not blocking. */
export function blockingKind(line: Pick<LopLine, 'blocking' | 'placeholder'>): BlockingKind {
  if (line.placeholder) return 'placeholder'
  return line.blocking ? 'blocking' : 'not_blocking'
}

export const BLOCKING_LABEL: Record<BlockingKind, string> = {
  blocking: 'Blocking',
  not_blocking: 'Not blocking',
  placeholder: 'Placeholders (template, not filled)',
}

/** Split lines into blocking / not blocking / placeholders, keeping their order. */
export function splitBlocking<T extends Pick<LopLine, 'blocking' | 'placeholder'>>(lines: T[]): Record<BlockingKind, T[]> {
  const out: Record<BlockingKind, T[]> = { blocking: [], not_blocking: [], placeholder: [] }
  for (const l of lines) out[blockingKind(l)].push(l)
  return out
}

/** Why a PDB topic is not blocking, in words ("committed to Jan 10"), or null. */
export function notBlockingReason(line: Pick<LopLine, 'kind' | 'committed_until' | 'pdb_handover_impact' | 'blocking' | 'placeholder'>): string | null {
  if (line.kind !== 'pdb_topic' || line.blocking || line.placeholder) return null
  if (line.committed_until) return `committed to ${shortDay(line.committed_until)}`
  if (line.pdb_handover_impact === 'committed') return 'committed to a date'
  return null
}

/** TWOS location: is the tool at KTX? Unknown counts as in house (older feeds send nothing). */
export function inHouse(location: string | null | undefined): boolean {
  // a tool at an outside shop (external_repair) is ours and has been here: not greyed out (Christoph 2026-12-15)
  return !location || location === 'in_production' || location === 'ready' || location === 'external_repair'
}

/** Why a tool is not here, in words; null when it is in house. */
export function notHereLabel(location: string | null | undefined, lang: 'de' | 'en' = 'en'): string | null {
  if (inHouse(location)) return null
  if (location === 'incoming') return lang === 'de' ? 'noch nicht im Haus' : 'not here yet'
  return lang === 'de' ? 'nicht im Haus' : 'not in house'
}

/** "at hitech, back Jan 8" for a tool at an outside shop (TWOS open movement); null when it is here. */
export function awayLabel(t: { status?: string | null; away_at?: string | null; expected_back?: string | null },
  lang: 'de' | 'en' = 'en'): string | null {
  if (!t.away_at && t.status !== 'external_repair') return null
  const where = t.away_at ?? (lang === 'de' ? 'externer Werkstatt' : 'an outside shop')
  const back = t.expected_back
    ? (lang === 'de' ? `, zurueck ${t.expected_back.slice(8, 10)}.${t.expected_back.slice(5, 7)}.${t.expected_back.slice(0, 4)}`
      : `, back ${shortDay(t.expected_back)}`)
    : (lang === 'de' ? ', Rueckgabe offen' : ', back date not set')
  return lang === 'de' ? `extern bei ${where}${back}` : `at ${where}${back}`
}

/** No new sampling date is needed while a full handover runs (Christoph 2026-12-15): the guided run is
 *  the run. A rejection brings the flag back. A technical handover can run in parallel with samplings,
 *  so it never exempts. */
export function samplingExempt(h: { state: string; stage: string; blockers: string[] } | null | undefined): boolean {
  return !!h && h.state === 'running' && h.stage === 'full' && !h.blockers.some((b) => / rejected$/.test(b))
}
