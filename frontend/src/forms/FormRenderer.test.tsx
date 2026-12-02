import { describe, it, expect, vi } from 'vitest';
import { render, screen, fireEvent, cleanup } from '@testing-library/react';
import FormRenderer from './FormRenderer';
import type { FormDefinitionBody } from './types';

const body: FormDefinitionBody = {
  key: 'all', version: 1, title: 'All', cardinality: 'single', gate_items: false, sep_items: [], signatures: [], required_for_submit: [],
  sections: [
    { id: 'h', title: 'Header', kind: 'fields', fields: [
      { id: 't', label: 'Text', type: 'text' }, { id: 'm', label: 'Multi', type: 'multiline' },
      { id: 'n', label: 'Num', type: 'number' }, { id: 'd', label: 'Date', type: 'date' },
      { id: 'b', label: 'Check', type: 'checkbox' }, { id: 'c', label: 'Choice', type: 'choice', options: ['a', 'b'] },
      { id: 'mc', label: 'Multi choice', type: 'multichoice', options: ['x', 'y'] },
      { id: 'u', label: 'User', type: 'user' }, { id: 'dbl', label: 'Double', type: 'computed', expr: 'n * 2', help: 'twice n' },
    ] },
    { id: 'rows', title: 'Rows', kind: 'table', columns: [
      { id: 'q', label: 'Q', type: 'number' }, { id: 'r', label: 'R', type: 'computed', expr: 'q * 2', help: 'twice q' },
    ], footer: [{ label: 'Sum R', expr: 'sum(r)' }] },
  ],
};

describe('FormRenderer', () => {
  it('renders every field type, recomputes on change, adds rows', () => {
    const onChange = vi.fn();
    render(<FormRenderer body={body} data={{ h: { n: 2 }, rows: [] }} onChange={onChange} users={[{ id: 1, name: 'Eng' }]} />);
    expect(screen.getByLabelText('Text')).toBeTruthy();
    expect(screen.getByLabelText('Multi')).toBeTruthy();
    expect(screen.getByLabelText('Date')).toBeTruthy();
    expect(screen.getByLabelText('Check')).toBeTruthy();
    expect(screen.getByLabelText('Choice')).toBeTruthy();
    expect(screen.getByLabelText('User')).toBeTruthy();
    expect(screen.getByText('twice n')).toBeTruthy();
    expect(screen.getByText('4')).toBeTruthy(); // computed double shown
    expect(screen.getByText('R = twice q')).toBeTruthy(); // column legend
    fireEvent.change(screen.getByLabelText('Num'), { target: { value: '5' } });
    expect(onChange).toHaveBeenLastCalledWith(expect.objectContaining({ h: expect.objectContaining({ n: 5, dbl: 10 }) }));
    fireEvent.click(screen.getByRole('button', { name: /add row/i }));
    const last = onChange.mock.calls[onChange.mock.calls.length - 1][0];
    expect((last.rows as unknown[]).length).toBe(1);
    cleanup();
  });

  it('read-only renders no inputs or add-row', () => {
    render(<FormRenderer body={body} data={{ h: { t: 'hello' }, rows: [{ q: 1 }] }} onChange={() => {}} readOnly users={[]} />);
    expect(screen.queryByRole('button', { name: /add row/i })).toBeNull();
    expect(screen.getByText('hello')).toBeTruthy();
    cleanup();
  });

  it('sections without an owner show no owner and stay editable', () => {
    render(<FormRenderer body={body} data={{ h: {}, rows: [] }} onChange={() => {}} users={[]} lockedSections={[]} />);
    expect(screen.queryByText(/owner:/i)).toBeNull();
    expect(screen.queryByText(/read-only for you/i)).toBeNull();
    expect(screen.getByLabelText('Text').tagName).toBe('INPUT');
    expect(screen.getByRole('button', { name: /add row/i })).toBeTruthy();
    cleanup();
  });
});

// Sections with owner_departments: the reader fills in their own, the rest is read-only and names its owner.
const owned: FormDefinitionBody = {
  key: 'owned', version: 1, title: 'Owned', cardinality: 'single', gate_items: false, sep_items: [], signatures: [], required_for_submit: [],
  sections: [
    { id: 'sales', title: 'Sales part', kind: 'fields', owner_departments: ['Sales'], fields: [{ id: 'a', label: 'Sales answer', type: 'text' }] },
    { id: 'quality', title: 'Quality part', kind: 'fields', owner_departments: ['Quality'], fields: [{ id: 'b', label: 'Quality answer', type: 'text' }] },
    { id: 'risks', title: 'Engineering risks', kind: 'table', owner_departments: ['Development', 'Tool Engineer'],
      columns: [{ id: 'risk', label: 'Risk', type: 'text' }] },
    { id: 'open', title: 'Open part', kind: 'fields', fields: [{ id: 'c', label: 'Open answer', type: 'text' }] },
  ],
};
const ownedData = { sales: { a: 'mine' }, quality: { b: 'theirs' }, risks: [{ risk: 'flash' }], open: {} };

describe('FormRenderer section owners', () => {
  it('locks the sections of other owners and says who fills them in', () => {
    const onChange = vi.fn();
    render(<FormRenderer body={owned} data={ownedData} onChange={onChange} users={[]} lockedSections={['quality', 'risks']} />);
    // every owned section names its owner departments, the unowned one does not
    expect(screen.getByText('Owner: Sales')).toBeTruthy();
    expect(screen.getByText('Owner: Quality')).toBeTruthy();
    expect(screen.getByText('Owner: Development')).toBeTruthy();
    expect(screen.getByText('Owner: Tool Engineer')).toBeTruthy();
    expect(screen.getAllByText(/^Owner:/).length).toBe(4);
    // who holds a department is not known here, so nothing claims that nobody does
    expect(screen.queryByText(/nobody/i)).toBeNull();
    // own and unowned sections are inputs; the locked ones are plain values with the reason
    expect(screen.getByLabelText('Sales answer').tagName).toBe('INPUT');
    expect(screen.getByLabelText('Open answer').tagName).toBe('INPUT');
    expect(screen.queryByDisplayValue('theirs')).toBeNull();
    expect(screen.getByText('theirs')).toBeTruthy();
    expect(screen.getByText(/read-only for you: only the responsible or backup for Quality on the project team/i)).toBeTruthy();
    expect(screen.getByText(/responsible or backup for Development or Tool Engineer on the project team/i)).toBeTruthy();
    expect(screen.getAllByText(/read-only for you/i).length).toBe(2);
    expect(screen.queryByRole('button', { name: /add row/i })).toBeNull();
    expect(screen.queryByRole('button', { name: /remove row/i })).toBeNull();
    // editing the own section still works and leaves the locked data as it was
    fireEvent.change(screen.getByLabelText('Sales answer'), { target: { value: 'changed' } });
    expect(onChange).toHaveBeenLastCalledWith(expect.objectContaining({ sales: { a: 'changed' }, quality: { b: 'theirs' } }));
    cleanup();
  });

  it('an owner (or admin) with nothing locked edits every section', () => {
    render(<FormRenderer body={owned} data={ownedData} onChange={() => {}} users={[]} lockedSections={[]} />);
    expect(screen.getByLabelText('Quality answer').tagName).toBe('INPUT');
    expect(screen.getByRole('button', { name: /add row/i })).toBeTruthy();
    expect(screen.queryByText(/read-only for you/i)).toBeNull();
    cleanup();
  });

  it('a submitted form is read-only for everyone without the per-reader note', () => {
    render(<FormRenderer body={owned} data={ownedData} onChange={() => {}} users={[]} readOnly lockedSections={['quality']} />);
    expect(screen.queryByText(/read-only for you/i)).toBeNull();
    expect(screen.getByText('Owner: Quality')).toBeTruthy();
    expect(screen.queryByDisplayValue('mine')).toBeNull();
    cleanup();
  });

  it('names the people who hold a section and says when nobody does', () => {
    const sectionOwners = {
      sales: [{ department: 'Sales', people: ['Karl Limburg', 'Jubei Hughes'] }],
      quality: [{ department: 'Quality', people: ['Udo Schwabe'] }],
      risks: [{ department: 'Development', people: [] }, { department: 'Tool Engineer', people: [] }],
    };
    render(<FormRenderer body={owned} data={ownedData} onChange={() => {}} users={[]}
      lockedSections={['quality', 'risks']} sectionOwners={sectionOwners} />);
    expect(screen.getByText('Owner: Sales · Karl Limburg, Jubei Hughes')).toBeTruthy();
    expect(screen.getByText('Owner: Quality · Udo Schwabe')).toBeTruthy();
    expect(screen.getAllByText('· nobody yet').length).toBe(2);
    // a section nobody holds says so instead of pointing the reader to an owner who does not exist
    expect(screen.getByText('Nobody on the project team holds Development or Tool Engineer yet. Only an admin can fill this section.')).toBeTruthy();
    expect(screen.getAllByText(/read-only for you/i).length).toBe(1);
    cleanup();
  });

  it('a section with one department held is not called vacant, and an admin sees the vacant ones too', () => {
    const sectionOwners = {
      sales: [{ department: 'Sales', people: [] }],
      quality: [{ department: 'Quality', people: ['Udo Schwabe'] }],
      risks: [{ department: 'Development', people: ['Christoph Demmler'] }, { department: 'Tool Engineer', people: [] }],
    };
    render(<FormRenderer body={owned} data={ownedData} onChange={() => {}} users={[]} lockedSections={[]} sectionOwners={sectionOwners} />);
    expect(screen.getByText('Nobody on the project team holds Sales yet. Only an admin can fill this section.')).toBeTruthy();
    expect(screen.getAllByText(/nobody on the project team/i).length).toBe(1);
    expect(screen.getByText('Owner: Development · Christoph Demmler')).toBeTruthy();
    expect(screen.getByLabelText('Sales answer').tagName).toBe('INPUT');   // nothing locked: the admin fills it
    cleanup();
  });
});
