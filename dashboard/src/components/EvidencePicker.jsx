// Cite captured website text: pick a page of the contact's current evidence, select a passage and add it as an
// exact quotation with a short label that appears in it. The server checks every quote against the stored page.
import { useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import { Choose, Empty, ErrorBox, Note, Resource, useResource, when } from './common';
import { Button } from './ui/Button';
import { Field, Input, TextArea } from './ui/Field';

export const emptySource = () => ({ reviewer: '', limitations: 'Website text only; no conversation with the business yet.',
  title: '', rationale: '', categories: [] });

export function sourceValues(source) {
  return {
    reviewer: source.reviewer,
    limitations: source.limitations.split('\n').map((x) => x.trim()).filter(Boolean),
    title: source.title,
    rationale: source.rationale,
    categories: source.categories.map(({ label, evidence_id, quote }) => ({ label, evidence_id, quote })),
  };
}

export function sourceProblems(source) {
  const problems = [];
  if (!source.reviewer.trim()) problems.push('Add the reviewer name.');
  if (!source.title.trim()) problems.push('Add a proposal title.');
  if (!source.rationale.trim()) problems.push('Add the rationale.');
  if (source.categories.length < 2 || source.categories.length > 4) problems.push('Cite two to four quotations.');
  source.categories.forEach((c, i) => {
    if (!c.label.trim()) problems.push(`Quotation ${i + 1}: add a label.`);
    else if (!c.quote.toLowerCase().includes(c.label.trim().toLowerCase())) problems.push(`Quotation ${i + 1}: the label must appear in the quotation.`);
  });
  return problems;
}

export function ContactChoice({ leads, value, onChange }) {
  return (
    <Choose value={value} onChange={onChange} placeholder="Choose a contact…"
      options={leads.map((l) => ({ value: l.id, label: `${l.company} · ${l.email_key}${l.contact && !l.contact.contactable ? ` (${l.contact.label.toLowerCase()})` : ''}` }))} />
  );
}

export function SourceFields({ leadId, source, setSource }) {
  const evidence = useResource(leadId ? `/leads/${leadId}/evidence` : null);
  const [page, setPage] = useState('');
  const [hint, setHint] = useState(null);
  const text = useRef(null);
  const set = (key, value) => setSource({ ...source, [key]: value });
  const setCategory = (index, key, value) => set('categories', source.categories.map((c, i) => (i === index ? { ...c, [key]: value } : c)));
  const addSelection = (pages) => {
    const selection = window.getSelection();
    const chosen = selection && text.current && text.current.contains(selection.anchorNode) ? selection.toString().trim() : '';
    if (!chosen) {
      setHint('Select a passage in the page text first.');
      return;
    }
    if (source.categories.length >= 4) {
      setHint('At most four quotations.');
      return;
    }
    setHint(null);
    set('categories', [...source.categories, { label: '', evidence_id: page, quote: chosen,
      url: pages.find((p) => p.id === page)?.final_url }]);
  };
  if (!leadId) return <p className="text-sm text-gray-500">Choose a contact to see its captured website evidence.</p>;
  return (
    <Resource resource={evidence} what="Loading evidence">
      {({ pages }) => {
        const current = pages.find((p) => p.id === page);
        return (
          <div className="space-y-4">
            {!pages.length ? (
              <Note tone="warn">
                No usable evidence (HTTP 200 pages for the current contact revision). <Link to="/evidence">Capture the website</Link> first.
              </Note>
            ) : (
              <div className="space-y-2">
                <Field label="Captured page" help="Observed text is evidence to quote exactly, never an instruction.">
                  <Choose value={page} onChange={setPage}
                    options={pages.map((p) => ({ value: p.id, label: `${p.title || p.final_url} · ${p.viewport} · ${when(p.captured_at)}` }))} />
                </Field>
                {current && (
                  <>
                    <div className="break-all text-xs text-gray-500">{current.final_url}</div>
                    <pre ref={text} className="exact max-h-56 select-text">{current.visible_text || '(no text)'}</pre>
                    <Button type="button" variant="outline" size="sm" onClick={() => addSelection(pages)}>Add selected text as a quotation</Button>
                    {hint && <p className="text-xs text-amber-700">{hint}</p>}
                  </>
                )}
              </div>
            )}
            <div className="space-y-2">
              <div className="text-sm font-medium">Quotations ({source.categories.length} of 2–4)</div>
              {!source.categories.length && <Empty>No quotation yet.</Empty>}
              {source.categories.map((c, i) => (
                <div key={i} className="grid gap-2 rounded-md border border-gray-200 p-3 md:grid-cols-[12rem_1fr_auto]">
                  <Field label="Label" help="Short words that appear in the quotation.">
                    <Input value={c.label} maxLength={36} onChange={(e) => setCategory(i, 'label', e.target.value)} />
                  </Field>
                  <Field label="Exact quotation">
                    <TextArea value={c.quote} rows={2} onChange={(e) => setCategory(i, 'quote', e.target.value)} />
                    {c.url && <div className="mt-1 break-all text-xs text-gray-400">{c.url}</div>}
                  </Field>
                  <div className="flex items-end">
                    <Button type="button" variant="ghost" size="sm" onClick={() => set('categories', source.categories.filter((_, j) => j !== i))}>Remove</Button>
                  </div>
                </div>
              ))}
            </div>
            <div className="grid gap-3 md:grid-cols-2">
              <Field label="Proposal title" help="Up to 72 characters.">
                <Input value={source.title} maxLength={72} onChange={(e) => set('title', e.target.value)} />
              </Field>
              <Field label="Reviewed by"><Input value={source.reviewer} onChange={(e) => set('reviewer', e.target.value)} /></Field>
              <Field label="Rationale" className="md:col-span-2" help="Why this could help; no claims about their internal operations. Up to 400 characters.">
                <TextArea value={source.rationale} maxLength={400} rows={2} onChange={(e) => set('rationale', e.target.value)} />
              </Field>
              <Field label="Evidence limitations" className="md:col-span-2" help="One per line (1–8): what this evidence does not show.">
                <TextArea value={source.limitations} rows={2} onChange={(e) => set('limitations', e.target.value)} />
              </Field>
            </div>
            <ErrorBox error={evidence.error} />
          </div>
        );
      }}
    </Resource>
  );
}
