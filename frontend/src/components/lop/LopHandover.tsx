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
    ready: { technical: 'Ready for technical handover', full: 'Ready for full handover' },
    blocked: { technical: 'Technical handover blocked', full: 'Full handover blocked' },
    run: 'run', waiting: 'waiting on', blockers: (n: number) => `${n} blocker${n === 1 ? '' : 's'}`,
  },
  de: {
    running: { technical: 'Technische Uebergabe laeuft', full: 'Komplette Uebergabe laeuft' },
    ready: { technical: 'Bereit fuer technische Uebergabe', full: 'Bereit fuer komplette Uebergabe' },
    blocked: { technical: 'Technische Uebergabe blockiert', full: 'Komplette Uebergabe blockiert' },
    run: 'Lauf', waiting: 'wartet auf', blockers: (n: number) => `${n} ${n === 1 ? 'Blocker' : 'Blocker'}`,
  },
} as const

function day(iso: string, lang: Lang) {
  return lang === 'de' ? `${iso.slice(8, 10)}.${iso.slice(5, 7)}.` : shortDay(iso)
}

export default function HandoverCell({ h, lang = 'en' }: { h: PdbHandover | null | undefined; lang?: Lang }) {
  if (!h) return null
  const t = T[lang]
  const blocked = h.blockers.length > 0
  const tone = h.state === 'running'
    ? (blocked ? 'border-red-500 bg-red-950/50 text-red-100' : 'border-sky-500 bg-sky-950/50 text-sky-100')
    : h.state === 'blocked' ? 'border-amber-600 bg-amber-950/40 text-amber-100' : 'border-emerald-600 bg-emerald-950/40 text-emerald-100'
  const label = t[h.state][h.stage]
  const sub = h.state === 'running'
    ? [h.run_date ? `${t.run} ${day(h.run_date, lang)}` : null,
      h.waiting_on?.length ? `${t.waiting} ${h.waiting_on.join(', ')}` : null].filter(Boolean).join(' · ')
    : ''
  return (
    <div data-testid="handover-cell" className="min-w-[10rem]">
      <span className={`inline-block whitespace-nowrap rounded border px-1.5 text-[11px] font-medium print:border-slate-400 print:bg-transparent print:text-black ${tone}`}>
        {label}
      </span>
      {sub && <div className="mt-0.5 text-[11px] text-slate-400 print:text-slate-700">{sub}</div>}
      {blocked && (
        <ul data-testid="handover-blockers" className="mt-0.5 list-disc pl-4 text-[11px] text-red-300 print:text-black"
          title={h.blockers.join('\n')}>
          {h.blockers.slice(0, 2).map((b) => <li key={b} className="line-clamp-2">{b}</li>)}
          {h.blockers.length > 2 && <li className="list-none">+ {t.blockers(h.blockers.length - 2)}</li>}
        </ul>
      )}
    </div>
  )
}
