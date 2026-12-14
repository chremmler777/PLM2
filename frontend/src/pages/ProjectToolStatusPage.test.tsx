import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { render, screen, cleanup, fireEvent, within } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import ProjectToolStatusPage, { TEXT, dayText } from './ProjectToolStatusPage'
import type { ToolStatusResponse } from '../types/lop'

const clientMocks = vi.hoisted(() => ({ get: vi.fn() }))
vi.mock('../api/client', () => ({ default: clientMocks, API_BASE_URL: '' }))

const legend: ToolStatusResponse['legend'] = {
  stages: [
    { stage: 'optimization', letters: 'C / -', de: 'In Optimierung, nicht serienfaehig', en: 'In optimization, not ready for series' },
    { stage: 'technical_ready', letters: 'B / B', de: 'Technische Uebergabe kann starten', en: 'Technical handover can start' },
    { stage: 'full_handover', letters: 'A / A', de: 'Guided Run erledigt', en: 'Guided run done' },
  ],
  notes: { de: ['Schreibweise Prozess / Werkzeug'], en: ['Written process / tool'] },
}

const answer: ToolStatusResponse = {
  project: { id: 12, code: '1748', name: 'BMW G6x' }, available: true, reason: null, legend,
  tools: [
    { tool_number: '3345', tool_name: 'UBV Mitte', ps: 'B', ts: 'B', stage: 'technical_ready',
      meaning: { de: 'Technische Uebergabe kann starten', en: 'Technical handover can start' },
      blocking: 2, not_blocking: 1, placeholder: 6, escalated_blocking: 1,
      next_blocking: { source: 'pdb', id: 7, title: 'Flash at parting line', department: 'Tool Shop', age_days: 40, due_date: null, urgent: true },
      next_sampling: { id: 1, start_date: '2026-12-18', machine: 'KM 1600-1', state: 'confirmed' },
      sampling_requested_week: null },
    { tool_number: '3346', tool_name: 'UBV Links', ps: 'A', ts: 'A', stage: 'full_handover',
      meaning: { de: 'Guided Run erledigt', en: 'Guided run done' },
      blocking: 0, not_blocking: 0, placeholder: 0, escalated_blocking: 0,
      next_blocking: null, next_sampling: null, sampling_requested_week: null },
    { tool_number: '3347', tool_name: 'UBV Rechts', ps: 'C', ts: 'C', stage: 'optimization',
      meaning: { de: 'In Optimierung, nicht serienfaehig', en: 'In optimization, not ready for series' },
      blocking: 0, not_blocking: 0, placeholder: 0, escalated_blocking: 0,
      next_blocking: null, next_sampling: null, sampling_requested_week: '2027-01-04' },
  ],
}

function mount() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={['/projects/12/lop/tool-status']}>
        <Routes><Route path="/projects/:projectId/lop/tool-status" element={<ProjectToolStatusPage />} /></Routes>
      </MemoryRouter>
    </QueryClientProvider>)
}

describe('ProjectToolStatusPage', () => {
  beforeEach(() => {
    window.localStorage.clear()
    clientMocks.get.mockReset()
    clientMocks.get.mockImplementation((url: string) =>
      Promise.resolve({ data: url === '/v1/lop/projects/12/tool-status' ? answer : [] }))
  })
  afterEach(cleanup)

  it('shows one row per tool in German first, then in English on the switch', async () => {
    mount()
    const rows = await screen.findAllByTestId('tool-status-row')
    expect(rows).toHaveLength(3)
    expect(screen.getByRole('heading', { level: 1 }).textContent).toContain('Werkzeugstatus')
    expect(rows[0].textContent).toContain('3345')
    expect(rows[0].textContent).toContain('UBV Mitte')
    expect(rows[0].textContent).toContain('Technische Uebergabe kann starten')
    expect(rows[0].textContent).toContain('Flash at parting line')
    expect(rows[0].textContent).toContain('40 Tage offen')
    expect(rows[0].textContent).toContain('eskaliert')
    expect(rows[0].textContent).toContain('18.12.2026')
    expect(rows[0].textContent).toContain('6 leere Vorlagen')
    expect(rows[2].textContent).toContain('keine geplant')
    expect(rows[2].textContent).toContain('Woche ab 04.01.2027')
    expect(within(screen.getByTestId('tool-status-legend')).getByText('In Optimierung, nicht serienfaehig')).toBeTruthy()
    fireEvent.click(screen.getByTestId('tool-status-lang-en'))
    expect(screen.getByRole('heading', { level: 1 }).textContent).toContain('Tool status')
    expect(screen.getAllByTestId('tool-status-row')[0].textContent).toContain('Technical handover can start')
    cleanup()
    mount()                                         // the choice is kept in this browser
    await screen.findAllByTestId('tool-status-row')
    expect(screen.getByRole('heading', { level: 1 }).textContent).toContain('Tool status')
  })

  it('says when PDB cannot be reached', async () => {
    clientMocks.get.mockResolvedValue({ data: { ...answer, available: false, reason: 'PDB did not answer in time', tools: [] } })
    mount()
    expect((await screen.findByRole('alert')).textContent).toContain('PDB ist nicht erreichbar: PDB did not answer in time')
  })

  it('has German texts without umlauts and dates the German way', () => {
    const words = JSON.stringify(Object.values(TEXT.de).filter((v) => typeof v === 'string'))
    expect(words).not.toMatch(/[äöüÄÖÜß]/)
    expect(dayText('2026-12-18', 'de')).toBe('18.12.2026')
    expect(dayText('2026-12-18', 'en')).toBe('Dec 18')
  })
})
