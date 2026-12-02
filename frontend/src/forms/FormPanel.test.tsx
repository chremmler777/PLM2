import { describe, it, expect, vi } from 'vitest';
import { render, screen, waitFor, cleanup, fireEvent } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import FormPanel from './FormPanel';
import client from '../api/client';

// The real module exports the axios client as default plus API_BASE_URL, which
// the export link is built from — the mock has to carry both or the named
// import blows up at module load.
vi.mock('../api/client', () => ({
  default: {
    get: vi.fn(async (url: string) => {
      if (url === '/v1/forms/instances/7') return { data: {
        id: 7, project_id: 1, key: 'lop', title: 'Open Points List (LOP)', version: 1, implements: 'F-DVS-CORP-010', cardinality: 'single',
        status: 'submitted', data: { header: {}, points: [] }, owner_id: 1, owner_name: 'Eng', updated_by_name: 'Eng', updated_at: '2026-09-03T10:00:00',
        submitted_by_name: 'Eng', submitted_at: '2026-09-03T10:00:00', signatures: {}, references: [], sep_items: [],
        definition: { key: 'lop', version: 1, title: 'Open Points List (LOP)', cardinality: 'single', gate_items: false, sep_items: [], signatures: [], required_for_submit: [],
          sections: [{ id: 'header', title: 'Project', kind: 'fields', fields: [{ id: 'project_no', label: 'Project No.', type: 'text' }] }] },
        events: [{ id: 1, user_id: 1, user_name: 'Eng', event: 'submitted', role: null, diff: null, created_at: '2026-09-03T10:00:00' }],
      } };
      if (url === '/v1/forms/instances/8') return { data: {
        id: 8, project_id: 1, key: 'lop', title: 'Open Points List (LOP)', version: 1, implements: null, cardinality: 'single',
        status: 'draft', data: { header: {} }, owner_id: 1, owner_name: 'Eng', updated_by_name: 'Eng', updated_at: '2026-09-03T10:00:00',
        submitted_by_name: null, submitted_at: null, signatures: {}, references: [], sep_items: [],
        definition: { key: 'lop', version: 1, title: 'Open Points List (LOP)', cardinality: 'single', gate_items: false, sep_items: [], signatures: [], required_for_submit: [],
          sections: [{ id: 'header', title: 'Project', kind: 'fields', fields: [{ id: 'project_no', label: 'Project No.', type: 'text' }] }] },
        events: [],
      } };
      // 9: draft with owned sections, the reader owns `sales` only. 10: nothing is theirs.
      if (url === '/v1/forms/instances/9' || url === '/v1/forms/instances/10') return { data: {
        id: 9, project_id: 1, key: 'feasibility_agreement', title: 'Feasibility', version: 1, implements: null, cardinality: 'single',
        status: 'draft', data: { sales: { a: 'mine' }, quality: { b: 'theirs' } }, owner_id: 1, owner_name: 'Eng', updated_by_name: 'Eng',
        updated_at: '2026-09-03T10:00:00', submitted_by_name: null, submitted_at: null, signatures: { 'pm|sales': null }, references: [], sep_items: [],
        locked_sections: url.endsWith('/9') ? ['quality'] : ['sales', 'quality'], can_submit: url.endsWith('/9'),
        section_owners: { sales: [{ department: 'Sales', people: ['Karl Limburg'] }], quality: [{ department: 'Quality', people: ['Udo Schwabe'] }] },
        definition: { key: 'feasibility_agreement', version: 1, title: 'Feasibility', cardinality: 'single', gate_items: false, sep_items: [],
          signatures: ['pm|sales'], required_for_submit: ['sales.a'],
          sections: [
            { id: 'sales', title: 'Sales part', kind: 'fields', owner_departments: ['Sales'], fields: [{ id: 'a', label: 'Sales answer', type: 'text' }] },
            { id: 'quality', title: 'Quality part', kind: 'fields', owner_departments: ['Quality'], fields: [{ id: 'b', label: 'Quality answer', type: 'text' }] },
          ] },
        events: [],
      } };
      // 11: submitted, the either-or signature is pending. 12: Sales has signed it.
      // 13: as 11, read by someone who may neither reopen nor sign. 14: as 11, read by the Sales seat.
      if (['/v1/forms/instances/11', '/v1/forms/instances/12', '/v1/forms/instances/13', '/v1/forms/instances/14'].includes(url)) return { data: {
        id: 11, project_id: 1, key: 'feasibility_agreement', title: 'Feasibility', version: 1, implements: null, cardinality: 'single',
        status: 'submitted', data: { sales: {} }, owner_id: 1, owner_name: 'Eng', updated_by_name: 'Eng', updated_at: '2026-09-03T10:00:00',
        submitted_by_name: 'Eng', submitted_at: '2026-09-03T10:00:00', references: [], sep_items: [], locked_sections: [],
        can_submit: !url.endsWith('/13'),
        ...(url.endsWith('/13') ? { sign_roles: [] } : url.endsWith('/14') ? { sign_roles: ['sales'] } : {}),
        signatures: { 'pm|sales': url.endsWith('/12') ? { user_id: 2, user_name: 'Karl', at: '2026-09-04T10:00:00', role: 'sales' } : null },
        definition: { key: 'feasibility_agreement', version: 1, title: 'Feasibility', cardinality: 'single', gate_items: false, sep_items: [],
          signatures: ['pm|sales'], required_for_submit: ['sales.a'],
          sections: [{ id: 'sales', title: 'Sales part', kind: 'fields', owner_departments: ['Project Manager', 'Sales'],
            fields: [{ id: 'a', label: 'Sales answer', type: 'text' }] }] },
        events: [],
      } };
      if (url === '/v1/lessons/assignable-users') return { data: [{ id: 1, name: 'Eng' }] };
      throw new Error(url);
    }),
    post: vi.fn(async () => { throw { response: { status: 422, data: { detail: { message: 'Form is incomplete', missing: ['header.project_title', 'budget'] } } } }; }),
    patch: vi.fn(async () => ({ data: {} })),
  },
  API_BASE_URL: '',
}));

const toastMocks = vi.hoisted(() => ({ success: vi.fn(), error: vi.fn() }));
vi.mock('sonner', () => ({ toast: toastMocks }));

describe('FormPanel', () => {
  it('shows a submitted form read-only with reopen and export', async () => {
    const qc = new QueryClient();
    render(<QueryClientProvider client={qc}><FormPanel instanceId={7} onClose={() => {}} /></QueryClientProvider>);
    await waitFor(() => expect(screen.getByText('Open Points List (LOP)')).toBeTruthy());
    expect(screen.getByText('submitted')).toBeTruthy();
    expect(screen.getByRole('button', { name: /reopen/i })).toBeTruthy();
    expect(screen.getByRole('link', { name: /export pdf/i })).toBeTruthy();
    expect(screen.queryByRole('button', { name: /^save$/i })).toBeNull();
    cleanup();
  });

  it('names the still-empty fields when submit comes back incomplete', async () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
    render(<QueryClientProvider client={qc}><FormPanel instanceId={8} onClose={() => {}} /></QueryClientProvider>);
    const submit = await screen.findByRole('button', { name: /^submit$/i });
    fireEvent.click(submit);
    await waitFor(() => expect(toastMocks.error).toHaveBeenCalledWith(
      'Form is incomplete: header.project_title, budget'));
    cleanup();
  });

  const open = (id: number) => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
    render(<QueryClientProvider client={qc}><FormPanel instanceId={id} onClose={() => {}} /></QueryClientProvider>);
  };

  it('saves only the sections the reader may change', async () => {
    vi.mocked(client.patch).mockClear();
    open(9);
    fireEvent.change(await screen.findByLabelText('Sales answer'), { target: { value: 'new' } });
    expect(screen.getByText(/read-only for you: only the responsible or backup for Quality/i)).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: /^save$/i }));
    await waitFor(() => expect(client.patch).toHaveBeenCalledWith(
      '/v1/forms/instances/9', { data: { sales: { a: 'new' } } }));
    cleanup();
  });

  it('offers neither Save nor Submit to a reader who owns no section, and says who submits', async () => {
    open(10);
    await screen.findByText('Owner: Sales · Karl Limburg');
    expect(screen.getByText('Owner: Quality · Udo Schwabe')).toBeTruthy();
    expect(screen.queryByRole('button', { name: /^save$/i })).toBeNull();
    expect(screen.queryByRole('button', { name: /^submit$/i })).toBeNull();
    expect(screen.getByText('Only Sales on the project team, or an admin, can submit this form.')).toBeTruthy();
    expect(screen.getAllByText(/read-only for you/i).length).toBe(2);
    cleanup();
  });

  it('keeps Save and Submit for the owner of the section that must be complete', async () => {
    open(9);
    await screen.findByLabelText('Sales answer');
    expect(screen.getByRole('button', { name: /^save$/i })).toBeTruthy();
    expect(screen.getByRole('button', { name: /^submit$/i })).toBeTruthy();
    expect(screen.queryByText(/can submit this form/i)).toBeNull();
    cleanup();
  });

  it('offers neither Reopen nor a signature to a reader who holds no seat for them', async () => {
    open(13);
    expect(await screen.findByText('Only Project Manager or Sales on the project team, or an admin, can reopen this form.')).toBeTruthy();
    expect(screen.queryByRole('button', { name: /^reopen$/i })).toBeNull();
    expect(screen.queryByRole('button', { name: /^sign as/i })).toBeNull();
    expect(screen.getByText('pending')).toBeTruthy();
    cleanup();
  });

  it('offers only the signature role the reader holds on the project team', async () => {
    open(14);
    expect(await screen.findByRole('button', { name: 'Sign as SALES' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Sign as PM' })).toBeNull();
    expect(screen.getByRole('button', { name: /^reopen$/i })).toBeTruthy();
    cleanup();
  });

  it('offers each role of an either-or signature and signs as the one picked', async () => {
    vi.mocked(client.post).mockClear();
    open(11);
    expect(await screen.findByRole('button', { name: 'Sign as PM' })).toBeTruthy();
    expect(screen.getByRole('button', { name: /^reopen$/i })).toBeTruthy();
    expect(screen.getByText('pm or sales')).toBeTruthy();
    expect(screen.getByText('pending')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Sign as SALES' }));
    await waitFor(() => expect(client.post).toHaveBeenCalledWith('/v1/forms/instances/11/sign', { role: 'sales' }));
    cleanup();
  });

  it('shows who signed an either-or signature and offers no second one', async () => {
    open(12);
    expect(await screen.findByText(/^Karl as SALES · /)).toBeTruthy();
    expect(screen.queryByRole('button', { name: /^sign as/i })).toBeNull();
    cleanup();
  });
});
