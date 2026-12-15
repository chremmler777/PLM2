/**
 * Werkzeugstatus / tool status of one project, for readers outside
 * engineering (Christoph 2026-12-14, for Wolfgang Schubert and Matthias
 * Rautzenberg on 1748). One row per tool: the PS / TS letters as PDB holds
 * them, what they mean in plain words, the blocking points, the next blocking
 * point and the next sampling; a legend below. German by default with a
 * DE / EN switch (kept per browser), and a print button (the page prints
 * black on white). Read only: GET /v1/lop/projects/{id}/tool-status.
 */
import { useState } from 'react'
import { Link, useParams } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import { ArrowLeft, Printer } from 'lucide-react'
import { lopApi, lopKeys } from '../api/lop'
import { InlineError } from '../components/lop/lopUi'
import { lopErrorMessage } from '../components/lop/useLopWrite'
import { btnSm } from '../components/common/buttonStyles'
import { awayLabel, inHouse, notHereLabel, samplingExempt, shortDay } from '../lib/lop'
import HandoverCell from '../components/lop/LopHandover'
import type { ToolStage, ToolStatusRow } from '../types/lop'

export type Lang = 'de' | 'en'
const LANG_KEY = 'plm2.lop.toolStatusLang'

function readLang(): Lang {
  try { return window.localStorage.getItem(LANG_KEY) === 'en' ? 'en' : 'de' } catch { return 'de' }
}

/** Every word of the page in both languages (German with ae/oe/ue/ss). */
export const TEXT = {
  de: {
    title: 'Werkzeugstatus', back: 'Zurueck zur LOP', print: 'Drucken', loading: 'Lese PDB…',
    pdbDown: 'PDB ist nicht erreichbar', noTools: 'Keine Werkzeuge in TWOS/PDB.',
    tool: 'Werkzeug', name: 'Bezeichnung', ps: 'PS (Prozess)', ts: 'TS (Werkzeug)', meaning: 'Bedeutung',
    blocking: 'Blockierende Punkte', next: 'Naechster blockierender Punkt', sampling: 'Naechste Bemusterung',
    none: 'keine', nonePlanned: 'keine geplant', fullRunning: 'nicht noetig, komplette Uebergabe laeuft', notConfirmed: 'nicht bestaetigt',
    requested: (d: string) => `gewuenscht fuer Woche ab ${d}`,
    notBlocking: (n: number) => `+ ${n} nicht blockierend`, placeholders: (n: number) => `${n} leere Vorlagen`,
    open: (d: number) => `${d} Tage offen`, due: (d: string) => `faellig ${d}`, escalated: 'eskaliert', late: 'ueberfaellig',
    legend: 'Legende', letters: 'PS / TS', stand: 'Live aus PDB und der Projekt-LOP, Stand',
    summary: 'Werkzeuge je Status', source: { pdb: 'PDB', lop: 'LOP' },
  },
  en: {
    title: 'Tool status', back: 'Back to the LOP', print: 'Print', loading: 'Reading PDB…',
    pdbDown: 'PDB cannot be reached', noTools: 'No tools in TWOS/PDB.',
    tool: 'Tool', name: 'Name', ps: 'PS (process)', ts: 'TS (tool)', meaning: 'Meaning',
    blocking: 'Blocking points', next: 'Next blocking point', sampling: 'Next sampling',
    none: 'none', nonePlanned: 'none planned', fullRunning: 'not needed, full handover running', notConfirmed: 'not confirmed',
    requested: (d: string) => `asked for the week of ${d}`,
    notBlocking: (n: number) => `+ ${n} not blocking`, placeholders: (n: number) => `${n} empty templates`,
    open: (d: number) => `open ${d} d`, due: (d: string) => `due ${d}`, escalated: 'escalated', late: 'late',
    legend: 'Legend', letters: 'PS / TS', stand: 'Live from PDB and the project LOP, as of',
    summary: 'Tools per status', source: { pdb: 'PDB', lop: 'LOP' },
  },
} as const

/** 18.12.2026 (German) or "Dec 18" (English) from an ISO day, never shifted by the time zone. */
export function dayText(iso: string | null | undefined, lang: Lang): string {
  if (!iso) return ''
  const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(iso)
  if (!m) return iso
  return lang === 'de' ? `${m[3]}.${m[2]}.${m[1]}` : shortDay(iso)
}

const STAGE_TONE: Record<ToolStage, string> = {
  optimization: 'border-red-500/60 bg-red-950/40 text-red-100 print:border-red-700 print:text-red-800',
  qualifying: 'border-red-500/40 bg-red-950/20 text-red-100 print:border-red-700 print:text-red-800',
  technical_ready: 'border-amber-500/60 bg-amber-950/30 text-amber-100 print:border-amber-700 print:text-amber-800',
  technical_done: 'border-sky-500/60 bg-sky-950/30 text-sky-100 print:border-sky-700 print:text-sky-800',
  full_handover: 'border-emerald-500/60 bg-emerald-950/30 text-emerald-100 print:border-emerald-700 print:text-emerald-800',
  series_tool_open: 'border-amber-500/40 bg-amber-950/20 text-amber-100 print:border-amber-700 print:text-amber-800',
  not_started: 'border-slate-500 text-slate-300 print:text-slate-700',
  incomplete: 'border-slate-500 text-slate-300 print:text-slate-700',
}

const LETTER_TONE: Record<string, string> = {
  A: 'bg-emerald-800/70 text-emerald-50 print:bg-transparent print:text-emerald-800',
  B: 'bg-amber-700/70 text-amber-50 print:bg-transparent print:text-amber-800',
  C: 'bg-red-800/70 text-red-50 print:bg-transparent print:text-red-800',
}

function Letter({ v }: { v: string | null }) {
  if (!v) return <span className="text-slate-500">-</span>
  return (
    <span className={`inline-flex h-6 min-w-6 items-center justify-center rounded px-1.5 text-sm font-bold print:border print:border-current ${LETTER_TONE[v] ?? 'bg-slate-700 text-slate-100'}`}>
      {v}
    </span>
  )
}

function NextPoint({ row, lang }: { row: ToolStatusRow; lang: Lang }) {
  const t = TEXT[lang]
  const p = row.next_blocking
  if (!p) return <span className="text-slate-500">-</span>
  const bits: string[] = [t.source[p.source]]
  if (p.department) bits.push(p.department)
  if (p.age_days != null) bits.push(t.open(p.age_days))
  if (p.due_date) bits.push(t.due(dayText(p.due_date, lang)))
  return (
    <div>
      <div className="text-slate-100 print:text-black">{p.title}</div>
      <div className="text-[11px] text-slate-400 print:text-slate-700">
        {bits.join(' · ')}
        {p.urgent && <span className="ml-1.5 font-semibold text-red-300 print:text-red-800">{p.source === 'pdb' ? t.escalated : t.late}</span>}
      </div>
    </div>
  )
}

function NextSampling({ row, lang }: { row: ToolStatusRow; lang: Lang }) {
  const t = TEXT[lang]
  const s = row.next_sampling
  if (s) {
    return (
      <span className="tabular-nums">
        {dayText(s.start_date, lang)}
        {s.machine && <span className="text-slate-400 print:text-slate-700">{` · ${s.machine}`}</span>}
        {s.state !== 'confirmed' && <span className="ml-1 text-[11px] text-amber-300 print:text-amber-800">({t.notConfirmed})</span>}
      </span>
    )
  }
  if (row.stage === 'full_handover') return <span className="text-slate-500">-</span>
  if (samplingExempt(row.handover)) return <span className="text-slate-400 print:text-slate-700">{t.fullRunning}</span>
  return (
    <span className="text-red-300 print:text-red-800">
      {t.nonePlanned}
      {row.sampling_requested_week && (
        <span className="block text-[11px] text-slate-400 print:text-slate-700">{t.requested(dayText(row.sampling_requested_week, lang))}</span>
      )}
    </span>
  )
}

export default function ProjectToolStatusPage() {
  const projectId = Number(useParams().projectId)
  const [lang, setLangState] = useState<Lang>(readLang)
  const setLang = (l: Lang) => {
    setLangState(l)
    try { window.localStorage.setItem(LANG_KEY, l) } catch { /* private window: not kept */ }
  }
  const q = useQuery({
    queryKey: lopKeys.toolStatus(projectId),
    queryFn: () => lopApi.toolStatus(projectId),
    enabled: Number.isFinite(projectId),
  })
  const t = TEXT[lang]
  const data = q.data
  const stand = q.dataUpdatedAt ? new Date(q.dataUpdatedAt) : null
  const standText = stand
    ? stand.toLocaleString(lang === 'de' ? 'de-DE' : 'en-US', { dateStyle: 'medium', timeStyle: 'short' })
    : ''
  const perStage = new Map<ToolStage, number>()
  for (const r of data?.tools ?? []) perStage.set(r.stage, (perStage.get(r.stage) ?? 0) + 1)

  return (
    <div data-testid="tool-status-page" lang={lang} className="flex min-h-full flex-col p-6 print:bg-white print:p-0 print:text-black">
      <div className="mb-4 flex flex-wrap items-end justify-between gap-3">
        <div>
          <h1 className="text-2xl font-semibold tracking-tight text-slate-100 print:text-black">
            {data?.project?.code && <span className="tabular-nums">{data.project.code}</span>}
            {data?.project?.name && <span className="font-normal text-slate-300 print:text-slate-700"> {data.project.name}</span>}
            <span className="ml-3 text-base font-normal text-slate-400 print:text-slate-700">{t.title}</span>
          </h1>
          {stand && <p className="mt-0.5 text-xs text-slate-400 print:text-slate-700">{t.stand} {standText}</p>}
        </div>
        <div className="flex items-center gap-2 print:hidden">
          <div role="group" aria-label="Sprache / language" className="flex overflow-hidden rounded-lg border border-slate-600">
            {(['de', 'en'] as const).map((l) => (
              <button key={l} type="button" aria-pressed={lang === l} data-testid={`tool-status-lang-${l}`}
                onClick={() => setLang(l)}
                className={`px-2.5 py-1 text-xs font-medium ${lang === l ? 'bg-sky-700 text-white' : 'text-slate-300 hover:bg-slate-700'}`}>
                {l.toUpperCase()}
              </button>
            ))}
          </div>
          <button type="button" className={btnSm.secondary} onClick={() => window.print()}>
            <Printer aria-hidden="true" size={14} />{t.print}
          </button>
          <Link to={`/projects/${projectId}/lop`}
            className="inline-flex items-center gap-1.5 rounded text-sm text-sky-400 hover:text-sky-300 focus-visible:outline focus-visible:outline-2 focus-visible:outline-sky-400">
            <ArrowLeft aria-hidden="true" size={14} />{t.back}
          </Link>
        </div>
      </div>

      {q.isLoading ? (
        <p className="text-sm text-slate-400">{t.loading}</p>
      ) : q.isError ? (
        <InlineError>{lopErrorMessage(q.error, 'The tool status could not be loaded.')}</InlineError>
      ) : !data ? null : !data.available ? (
        <p role="alert" className="text-sm text-amber-300">{t.pdbDown}{data.reason ? `: ${data.reason}` : ''}</p>
      ) : (
        <>
          {data.tools.length === 0 ? <p className="text-sm text-slate-400">{t.noTools}</p> : (
            <>
              <div data-testid="tool-status-summary" className="mb-3 flex flex-wrap gap-1.5 text-xs" aria-label={t.summary}>
                {data.legend.stages.filter((s) => perStage.has(s.stage)).map((s) => (
                  <span key={s.stage} className={`rounded border px-2 py-1 ${STAGE_TONE[s.stage]}`}>
                    <span className="font-semibold tabular-nums">{perStage.get(s.stage)}</span> × {s.letters}
                  </span>
                ))}
              </div>
              <div className="overflow-x-auto rounded-lg border border-slate-700 bg-slate-800 print:border-slate-400 print:bg-white">
                <table className="w-full border-collapse text-sm" data-testid="tool-status-table">
                  <thead>
                    <tr className="text-left text-xs text-slate-400 print:text-slate-700">
                      <th className="px-3 py-2 font-medium">{t.tool}</th>
                      <th className="px-2 py-2 text-center font-medium">{t.ps}</th>
                      <th className="px-2 py-2 text-center font-medium">{t.ts}</th>
                      <th className="px-3 py-2 font-medium">{t.meaning}</th>
                      <th className="px-3 py-2 text-right font-medium">{t.blocking}</th>
                      <th className="px-3 py-2 font-medium">{t.next}</th>
                      <th className="px-3 py-2 font-medium">{t.sampling}</th>
                    </tr>
                  </thead>
                  <tbody>
                    {data.tools.map((r) => (
                      <tr key={r.tool_number} data-testid="tool-status-row"
                        className={`border-t border-slate-700 align-top print:break-inside-avoid print:border-slate-300 print:text-black ${inHouse(r.location) ? 'text-slate-200' : 'text-slate-500 opacity-60'} ${inHouse(r.location) && r.stage !== 'full_handover' && !r.next_sampling && !samplingExempt(r.handover) ? 'bg-red-950/30 print:bg-red-50' : ''}`}>
                        <td className="px-3 py-2">
                          <div className="font-semibold tabular-nums">{r.tool_number}</div>
                          {r.tool_name && <div className="text-xs text-slate-400 print:text-slate-700">{r.tool_name}</div>}
                          {notHereLabel(r.location, lang) && (
                            <span data-testid="tool-status-not-here"
                              className="mt-0.5 inline-block rounded border border-slate-500 px-1 text-[10px] text-slate-300 print:text-slate-700">{notHereLabel(r.location, lang)}</span>
                          )}
                          {awayLabel({ status: r.location, away_at: r.away_at, expected_back: r.expected_back }, lang) && (
                            <span data-testid="tool-status-away"
                              className="mt-0.5 inline-block rounded border border-amber-700 px-1 text-[10px] text-amber-200 print:text-slate-700">
                              {awayLabel({ status: r.location, away_at: r.away_at, expected_back: r.expected_back }, lang)}</span>
                          )}
                          <div className="mt-1"><HandoverCell h={r.handover} lang={lang} /></div>
                        </td>
                        <td className="px-2 py-2 text-center"><Letter v={r.ps} /></td>
                        <td className="px-2 py-2 text-center"><Letter v={r.ts} /></td>
                        <td className="max-w-[22rem] px-3 py-2">
                          <span className={`inline-block rounded border px-2 py-0.5 text-xs ${STAGE_TONE[r.stage]}`}>{r.meaning[lang]}</span>
                        </td>
                        <td className="px-3 py-2 text-right tabular-nums">
                          <span className={r.blocking > 0 ? 'text-base font-semibold text-red-300 print:text-red-800' : 'text-slate-400'}>{r.blocking}</span>
                          {(r.not_blocking > 0 || r.placeholder > 0) && (
                            <div className="text-[11px] text-slate-500 print:text-slate-600">
                              {[r.not_blocking > 0 ? t.notBlocking(r.not_blocking) : null,
                                r.placeholder > 0 ? t.placeholders(r.placeholder) : null].filter(Boolean).join(', ')}
                            </div>
                          )}
                        </td>
                        <td className="max-w-[22rem] px-3 py-2"><NextPoint row={r} lang={lang} /></td>
                        <td className="px-3 py-2 whitespace-nowrap"><NextSampling row={r} lang={lang} /></td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </>
          )}
          <section data-testid="tool-status-legend" className="mt-5 max-w-4xl print:break-inside-avoid">
            <h2 className="mb-2 text-sm font-semibold text-slate-100 print:text-black">{t.legend}</h2>
            <table className="text-sm">
              <tbody>
                {data.legend.stages.map((s) => (
                  <tr key={s.stage} className="align-top">
                    <td className="whitespace-nowrap py-1 pr-4 font-semibold tabular-nums text-slate-100 print:text-black">{s.letters}</td>
                    <td className="py-1 text-slate-300 print:text-black">{s[lang]}</td>
                  </tr>
                ))}
              </tbody>
            </table>
            <ul className="mt-2 list-disc space-y-0.5 pl-5 text-xs text-slate-400 print:text-slate-700">
              {data.legend.notes[lang].map((n) => <li key={n}>{n}</li>)}
            </ul>
          </section>
        </>
      )}
    </div>
  )
}
