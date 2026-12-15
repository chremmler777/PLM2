/**
 * Handover state of a tool, from PDB (Christoph 2026-12-15): a running
 * technical / full handover with who it waits on, or whether the next one may
 * start, and what blocks it.
 */
import type { PdbHandover } from '../../types/lop'
import { shortDay } from '../../lib/lop'

type Lang = 'de' | 'en'

const T = {
  en: {
    running: { technical: 'Technical handover running', full: 'Full handover running' },
    ready: { technical: 'Plan the technical handover', full: 'Plan the full handover' },
    blocked: { technical: 'Technical handover blocked', full: 'Full handover blocked' },
    stage: { technical: 'Technical', full: 'Full' }, state: { running: 'running', ready: 'plan handover', blocked: 'blocked' },
    run: 'run', waiting: 'waiting on', blockers: (n: number) => `${n} blocker${n === 1 ? '' : 's'}`,
  },
  de: {
    running: { technical: 'Technische Uebergabe laeuft', full: 'Komplette Uebergabe laeuft' },
    ready: { technical: 'Technische Uebergabe planen', full: 'Komplette Uebergabe planen' },
    blocked: { technical: 'Technische Uebergabe blockiert', full: 'Komplette Uebergabe blockiert' },
    stage: { technical: 'Technisch', full: 'Komplett' }, state: { running: 'laeuft', ready: 'Uebergabe planen', blocked: 'blockiert' },
    run: 'Lauf', waiting: 'wartet auf', blockers: (n: number) => `${n} ${n === 1 ? 'Blocker' : 'Blocker'}`,
  },
} as const

/** PDB's gate sentences, said short (the full sentence stays in the tooltip). */
export function shortBlocker(msg: string, lang: Lang = 'en'): string {
  const de = lang === 'de'
  let m: RegExpMatchArray | null
  if ((m = msg.match(/^(\d+) open point\(s\) are past their due date/)))
    return de ? `${m[1]} Punkt(e) ueberfaellig` : `${m[1]} open point${m[1] === '1' ? '' : 's'} overdue`
  if ((m = msg.match(/^(\d+) open point\(s\) block/)))
    return de ? `${m[1]} offene(r) Punkt(e)` : `${m[1]} open point${m[1] === '1' ? '' : 's'}`
  if (/not confirmed in document control/.test(msg)) return de ? 'Prozessblatt nicht in Dokumentenlenkung' : 'sheet not in doc control'
  if (/process sheet.*not released/i.test(msg)) return de ? 'Prozessblatt nicht freigegeben' : 'process sheet not released'
  if (/released leading process sheet is for/.test(msg)) return de ? 'Prozessblatt fuer andere Maschine' : 'sheet is for another press'
  if ((m = msg.match(/^(.+) rejected$/))) return de ? `${m[1]} abgelehnt` : `${m[1]} rejected`
  if ((m = msg.match(/^(.+): answer past its deadline$/))) return de ? `${m[1]} Antwort ueberfaellig` : `${m[1]} answer overdue`
  return msg
}

function day(iso: string, lang: Lang) {
  return lang === 'de' ? `${iso.slice(8, 10)}.${iso.slice(5, 7)}.` : shortDay(iso)
}

export default function HandoverCell({ h, lang = 'en', compact = false }: {
  h: PdbHandover | null | undefined; lang?: Lang
  /** One line (the LOP tool table): badge, then the short reasons; full text in the tooltip. */
  compact?: boolean
}) {
  if (!h) return null
  const t = T[lang]
  const blocked = h.blockers.length > 0
  const tone = h.state === 'running'
    ? (blocked ? 'border-red-500 bg-red-950/50 text-red-100' : 'border-sky-500 bg-sky-950/50 text-sky-100')
    : h.state === 'blocked' ? 'border-amber-600 bg-amber-950/40 text-amber-100' : 'border-violet-500 bg-violet-950/50 text-violet-100'
  const label = t[h.state][h.stage]
  const sub = h.state === 'running'
    ? [h.run_date ? `${t.run} ${day(h.run_date, lang)}` : null,
      h.waiting_on?.length ? `${t.waiting} ${h.waiting_on.join(', ')}` : null].filter(Boolean).join(' · ')
    : ''
  const reasons = h.blockers.map((b) => shortBlocker(b, lang))
  if (compact) {
    const detail = blocked ? reasons.join(' · ')
      : h.state === 'ready' ? (lang === 'de' ? 'Gates erfuellt: Lauf buchen und starten' : 'gates met: book the run and start it') : sub
    return (
      <div data-testid="handover-cell" className="flex min-w-0 items-center gap-1.5"
        title={[label, sub, ...h.blockers].filter(Boolean).join('\n')}>
        <span className={`shrink-0 whitespace-nowrap rounded border px-1.5 text-[10px] font-medium ${tone}`}>
          {t.stage[h.stage]}: {t.state[h.state]}
        </span>
        {detail && <span data-testid={blocked ? 'handover-blockers' : undefined}
          className={`truncate text-[11px] ${blocked ? 'text-red-300' : 'text-slate-400'}`}>{detail}</span>}
      </div>
    )
  }
  return (
    <div data-testid="handover-cell" className="min-w-[10rem]">
      <span className={`inline-block whitespace-nowrap rounded border px-1.5 text-[11px] font-medium print:border-slate-400 print:bg-transparent print:text-black ${tone}`}>
        {label}
      </span>
      {sub && <div className="mt-0.5 text-[11px] text-slate-400 print:text-slate-700">{sub}</div>}
      {blocked && (
        <ul data-testid="handover-blockers" className="mt-0.5 list-disc pl-4 text-[11px] text-red-300 print:text-black"
          title={h.blockers.join('\n')}>
          {reasons.slice(0, 3).map((b) => <li key={b}>{b}</li>)}
          {h.blockers.length > 3 && <li className="list-none">+ {t.blockers(h.blockers.length - 3)}</li>}
        </ul>
      )}
    </div>
  )
}
