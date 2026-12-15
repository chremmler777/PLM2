/** Blocking / not blocking / template placeholders in the LOP (Christoph 2026-12-14). */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { render, screen, cleanup, fireEvent, within, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import LopPanel from './LopPanel'
import PdbStatusBox, { sortTools } from './PdbStatusBox'
import { lopLine, lopProject, pdbResponse, pdbTopic } from './lop.fixtures'
import { awayLabel, blockingKind, inHouse, notBlockingReason, notHereLabel, samplingExempt, splitBlocking } from '../../lib/lop'
import HandoverCell from './LopHandover'
import type { LopProjectResponse, PdbResponse, PdbTool } from '../../types/lop'

const clientMocks = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), patch: vi.fn(), put: vi.fn(), delete: vi.fn() }))
vi.mock('../../api/client', () => ({ default: clientMocks, API_BASE_URL: '' }))
vi.mock('sonner', () => ({ toast: { success: vi.fn(), error: vi.fn() } }))
vi.mock('../../contexts/AuthContext', () => ({ useAuth: () => ({ userId: 5, actingAsUser: null }) }))

let project: LopProjectResponse
let pdb: PdbResponse
let pdbAll: PdbResponse

function mount() {
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <LopPanel projectId={2} />
    </QueryClientProvider>)
}

const placeholder = (ref: string) => pdbTopic({
  ref_key: ref, text: `Sampling issue ${ref}`, blocking: false, placeholder: true, escalated: true, pdb_handover_impact: null,
})
const committed = pdbTopic({
  ref_key: '600', text: 'Cpk check', blocking: false, escalated: false, committed_until: '2027-01-10', pdb_handover_impact: 'committed',
})

describe('blocking helpers', () => {
  it('sorts lines into blocking, not blocking and placeholders', () => {
    expect(blockingKind({ blocking: true })).toBe('blocking')
    expect(blockingKind({ blocking: false })).toBe('not_blocking')
    expect(blockingKind({})).toBe('not_blocking')
    expect(blockingKind({ blocking: true, placeholder: true })).toBe('placeholder')
    const s = splitBlocking([pdbTopic(), committed, placeholder('1')])
    expect([s.blocking.length, s.not_blocking.length, s.placeholder.length]).toEqual([1, 1, 1])
    expect(notBlockingReason(committed)).toBe('committed to Jan 10')
    expect(notBlockingReason(pdbTopic())).toBeNull()
  })
})

describe('LOP split', () => {
  beforeEach(() => {
    project = lopProject({ lines: [
      lopLine({ id: 1, title: 'Gauge for trial', text: 'Gauge for trial', blocking: true }),
      lopLine({ id: 2, title: 'Info only', text: 'Info only', blocking: false }),
    ] })
    pdb = pdbResponse({
      topics: [pdbTopic(), committed, placeholder('1')],
      counts: { blocking: 1, not_blocking: 1, placeholder: 4, escalated_blocking: 1 },
    })
    pdbAll = pdbResponse({ topics: [pdbTopic(), committed, placeholder('1'), placeholder('2'), placeholder('3'), placeholder('4')] })
    window.localStorage.clear()
    for (const m of Object.values(clientMocks)) m.mockReset()
    clientMocks.get.mockImplementation((url: string, cfg?: { params?: { all?: boolean } }) => {
      if (url === '/v1/lop/projects/2') return Promise.resolve({ data: project })
      if (url === '/v1/lop/projects/2/pdb') return Promise.resolve({ data: cfg?.params?.all ? pdbAll : pdb })
      if (url === '/v1/projects/2/team') return Promise.resolve({ data: [] })
      return Promise.resolve({ data: [] })
    })
    clientMocks.patch.mockResolvedValue({ data: lopLine() })
  })
  afterEach(cleanup)

  it('shows the lines under Blocking and Not blocking', async () => {
    mount()
    await screen.findByTestId('lop-row-1')
    expect(screen.getByTestId('lop-part-header-blocking').textContent).toContain('Blocking (1)')
    expect(screen.getByTestId('lop-part-header-not_blocking').textContent).toContain('Not blocking (1)')
    const rows = screen.getAllByTestId(/^lop-row-\d+$/).map((r) => r.getAttribute('data-testid'))
    expect(rows).toEqual(['lop-row-1', 'lop-row-2'])         // blocking first
  })

  it('counts only blocking PDB topics and folds the placeholders away', async () => {
    mount()
    const group = await screen.findByTestId('lop-pdb-group')
    await waitFor(() => expect(within(group).getByText(/PDB topics: 1 blocking/)).toBeTruthy())
    expect(within(group).getByTestId('lop-pdb-escalated').textContent).toBe('1 escalated')   // the escalated placeholder does not count
    expect(within(group).getByTestId('lop-pdb-not-counted').textContent).toContain('1 not blocking · 4 placeholders')
    fireEvent.click(within(group).getByTestId('lop-pdb-toggle'))
    expect(await screen.findByTestId('lop-row-pdb-501')).toBeTruthy()
    expect(screen.getByTestId('lop-row-pdb-600')).toBeTruthy()
    expect(screen.getByTestId('lop-pdb-sub-placeholder').textContent).toContain('Placeholders (template, not filled) (4)')
    expect(screen.queryByTestId('lop-row-pdb-1')).toBeNull()                 // folded by default
    fireEvent.click(screen.getByTestId('lop-pdb-placeholders-toggle'))
    await waitFor(() => expect(clientMocks.get).toHaveBeenCalledWith('/v1/lop/projects/2/pdb', { params: { all: true } }))
    expect(await screen.findByTestId('lop-row-pdb-4')).toBeTruthy()
    expect(within(screen.getByTestId('lop-row-pdb-4')).getByTestId('lop-row-placeholder')).toBeTruthy()
  })

  it('lets the PM switch a line to blocking', async () => {
    mount()
    fireEvent.click(within(await screen.findByTestId('lop-row-2')).getByRole('button', { name: /edit line/i }))
    const editor = await screen.findByTestId('lop-editor-2')
    const toggle = within(editor).getByTestId('lop-blocking-2')
    expect(toggle.getAttribute('aria-pressed')).toBe('false')
    fireEvent.click(toggle)
    await waitFor(() => expect(clientMocks.patch).toHaveBeenCalledWith('/v1/lop/lines/2', { blocking: true }))
  })

  it('links to the tool status page', async () => {
    mount()
    await screen.findByTestId('lop-row-1')
    expect(screen.getByTestId('lop-tool-status-link').getAttribute('href')).toContain('/projects/2/lop/tool-status')
  })
})

describe('PdbStatusBox blocking', () => {
  afterEach(cleanup)
  it('per tool counts blocking topics only; the dialog groups them', () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    render(<QueryClientProvider client={qc}><PdbStatusBox pdb={pdbResponse({
      topics: [pdbTopic(), { ...committed, tool_number: '227701' }],
      counts: { blocking: 1, not_blocking: 1, placeholder: 0, escalated_blocking: 1 },
    })} /></QueryClientProvider>)
    const box = screen.getByTestId('pdb-status-box')
    expect(within(box).getByTestId('pdb-step-topics').textContent).toMatch(/^1blocking topic · 1 escalated \(\+ 1 not blocking, 0 placeholders\)/)
    fireEvent.click(within(box).getByTestId('pdb-box-toggle'))
    expect(within(box).getAllByTestId('pdb-tool-topics')[0].textContent).toBe('1')
    fireEvent.click(within(box).getByTestId('pdb-step-topics'))
    const dialog = screen.getByTestId('pdb-topics-dialog')
    expect(within(dialog).getByTestId('pdb-topics-part-blocking').textContent).toContain('Blocking (1)')
    expect(within(dialog).getByTestId('pdb-topics-part-not_blocking').textContent).toContain('committed to Jan 10')
  })

  it('the Not blocking count per tool opens the same list', () => {
    window.localStorage.clear()
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    const base = pdbResponse()
    const tools = base.status!.tools.map((t) => (t.tool_number === '227701' ? { ...t, open_topics: 2 } : t))
    render(<QueryClientProvider client={qc}><PdbStatusBox pdb={{ ...base, status: { ...base.status!, tools },
      topics: [pdbTopic(), { ...committed, tool_number: '227701' }],
      counts: { blocking: 1, not_blocking: 1, placeholder: 0, escalated_blocking: 1 },
    }} /></QueryClientProvider>)
    const box = screen.getByTestId('pdb-status-box')
    fireEvent.click(within(box).getByTestId('pdb-box-toggle'))
    const link = within(box).getAllByTestId('pdb-tool-not-blocking-open')[0]
    expect(link.textContent).toBe('1')
    fireEvent.click(link)
    const dialog = screen.getByTestId('pdb-topics-dialog')
    expect(within(dialog).getByTestId('pdb-topics-part-not_blocking').textContent).toContain('committed to Jan 10')
  })

  it('a click on the line (not a button) opens the quick look', async () => {
    mount()
    const row = await screen.findByTestId('lop-row-1')
    fireEvent.click(within(row).getByText('Gauge for trial'))
    const dlg = await screen.findByTestId('lop-line-overview')
    expect(dlg.textContent).toContain('Blocking: holds the next status step')
    fireEvent.click(within(dlg).getByRole('button', { name: /close/i }))
    fireEvent.click(within(screen.getByTestId('lop-row-2')).getByRole('button', { name: /(edit|open) line 2$/i }))
    expect(screen.queryByTestId('lop-line-overview')).toBeNull()   // the chevron opens the editor, not the quick look
  })

  it('sorts tools worst first by default, tool number on the switch', () => {
    const t = (tool_number: string, ps: string | null, ts: string | null, next = true) =>
      ({ tool_number, ps, ts, next_sampling: next ? { id: 1, start_date: '2027-01-05', state: 'confirmed' } : null }) as PdbTool
    const tools = [t('3350', 'A', 'A'), t('3348', 'B', 'B'), t('3360', 'C', 'C'), t('3349', 'B', 'B', false), t('3351', null, null)]
    expect(sortTools(tools, 'status').map((x) => x.tool_number)).toEqual(['3351', '3360', '3349', '3348', '3350'])
    expect(sortTools(tools, 'tool').map((x) => x.tool_number)).toEqual(['3348', '3349', '3350', '3351', '3360'])
  })
})

describe('tool location (TWOS)', () => {
  it('in house unless TWOS says incoming or out for repair', () => {
    expect([inHouse(null), inHouse('in_production'), inHouse('ready'), inHouse('incoming'), inHouse('external_repair')])
      .toEqual([true, true, true, false, true])          // at an outside shop is ours: not greyed out
    expect(notHereLabel('incoming')).toBe('not here yet')
    expect(notHereLabel('incoming', 'de')).toBe('noch nicht im Haus')
    expect(notHereLabel('external_repair')).toBeNull()
    expect(awayLabel({ status: 'external_repair', away_at: 'hitech', expected_back: '2027-01-08' })).toBe('at hitech, back Jan 8')
    expect(awayLabel({ status: 'external_repair', away_at: 'hitech', expected_back: '2027-01-08' }, 'de')).toBe('extern bei hitech, zurueck 08.01.2027')
    expect(awayLabel({ status: 'in_production' })).toBeNull()
  })

  it('greys out and marks a tool that is not here', () => {
    window.localStorage.clear()
    const base = pdbResponse()
    const tools = base.status!.tools.map((t) => (t.tool_number === '227702' ? { ...t, status: 'incoming' } : t))
    render(<QueryClientProvider client={new QueryClient()}><PdbStatusBox pdb={{ ...base, status: { ...base.status!, tools } }} /></QueryClientProvider>)
    fireEvent.click(screen.getByTestId('pdb-box-toggle'))
    const marks = screen.getAllByTestId('pdb-tool-not-here')
    expect(marks).toHaveLength(1)
    expect(marks[0].textContent).toBe('not here yet')
    expect(marks[0].closest('tr')!.className).toContain('text-slate-500')
    // a tool here without a sampling date gets a pale red line; the one not here does not
    const rows = screen.getAllByTestId('pdb-tool-row')
    expect(rows.filter((r) => r.className.includes('bg-red-950/30')).length).toBeGreaterThan(0)
    expect(marks[0].closest('tr')!.className).not.toContain('bg-red-950/30')
  })
})

describe('handover state (PDB)', () => {
  afterEach(cleanup)
  it('shows a running handover, who it waits on and its blockers', () => {
    render(<HandoverCell h={{ state: 'running', stage: 'technical', stage_label: 'x', run_date: '2026-12-18',
      waiting_on: ['Quality'], blockers: ['Molding rejected'] }} />)
    const c = screen.getByTestId('handover-cell')
    expect(c.textContent).toContain('Technical handover running')
    expect(c.textContent).toContain('run Dec 18 · waiting on Quality')
    expect(screen.getByTestId('handover-blockers').textContent).toContain('Molding rejected')
  })
  it('German: ready for the next stage', () => {
    render(<HandoverCell lang="de" h={{ state: 'ready', stage: 'full', stage_label: 'x', blockers: [] }} />)
    expect(screen.getByTestId('handover-cell').textContent).toBe('Komplette Uebergabe planen')
    expect(screen.queryByTestId('handover-blockers')).toBeNull()
  })
})

describe('sampling flag while a handover runs', () => {
  it('a running full handover needs no new sampling date until it is rejected; a technical one does', () => {
    expect(samplingExempt({ state: 'running', stage: 'full', blockers: [] })).toBe(true)
    expect(samplingExempt({ state: 'running', stage: 'full', blockers: ['Molding rejected'] })).toBe(false)
    expect(samplingExempt({ state: 'running', stage: 'technical', blockers: [] })).toBe(false)
    expect(samplingExempt({ state: 'ready', stage: 'full', blockers: [] })).toBe(false)
    expect(samplingExempt(null)).toBe(false)
  })
})
