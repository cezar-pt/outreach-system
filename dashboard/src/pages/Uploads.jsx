// CSV uploads: choose a file -> automatic column recognition (a small column choice only when the business name or
// email column is not recognized) -> preview counts and a few rows -> campaign name -> Create campaign. Nothing is
// written before Create; the new campaign contains exactly the rows of this file (never other stored contacts).
import { useEffect, useMemo, useRef, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { api, requestKey } from '../api';
import { ErrorBox, Note, Page, plainMessage, useJob, useResource } from '../components/common';
import { OperatorPrompt, useOperator } from '../components/Operator';
import { Button } from '../components/ui/Button';
import { Card, CardTitle } from '../components/ui/Card';
import { Field, Input, Select } from '../components/ui/Field';
import { FileUploadArea } from '../components/ui/FileUploadArea';

const chosenColumns = (mapping) => Object.fromEntries(Object.entries(mapping).filter(([, field]) => field));

const SEPARATORS = [[',', 'Comma'], [';', 'Semicolon'], ['\t', 'Tab'], ['|', 'Vertical bar']];

function suggestName(filename) {
  const stem = filename.replace(/\.csv$/i, '').toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '').slice(0, 40);
  const day = new Date().toISOString().slice(0, 10);
  return `${stem || 'campaign'}-${day}`.slice(0, 64);
}

function Count({ value, label, tone }) {
  const tones = { ok: 'text-green-700', warn: 'text-amber-700', bad: 'text-red-700' };
  return (
    <div className="min-w-[8rem] flex-1 rounded-md border border-gray-200 bg-white p-3">
      <div className={`text-2xl font-bold ${tones[tone] || 'text-gray-900'}`}>{value}</div>
      <div className="text-xs text-gray-600">{label}</div>
    </div>
  );
}

function Mapping({ preview, mapping, onChange }) {
  const fields = preview.fields;
  const chosen = (header) => mapping[header] ?? preview.columns.find((c) => c.header === header)?.field ?? '';
  return (
    <Card className="space-y-3" data-testid="mapping">
      <CardTitle>Which columns hold the business name and the email address?</CardTitle>
      <p className="text-sm text-gray-600">
        The file’s column names were not recognized for: {preview.missing.map((f) => fields[f]).join(' and ')}. Choose them
        below; other columns are optional.
      </p>
      <div className="grid gap-3 md:grid-cols-2">
        {preview.headers.map((header) => (
          <Field key={header} label={`Column “${header}”`}>
            <Select value={chosen(header)} onChange={(e) => onChange({ ...mapping, [header]: e.target.value })}>
              <option value="">Not used</option>
              {Object.entries(fields).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
            </Select>
          </Field>
        ))}
      </div>
    </Card>
  );
}

function Problems({ preview }) {
  const { invalid, duplicates, blocked, counts } = preview;
  if (!counts.invalid && !counts.duplicates && !counts.blocked) return null;
  return (
    <details className="rounded-md border border-gray-200 bg-white p-3 text-sm" data-testid="row-problems">
      <summary className="cursor-pointer font-medium text-gray-800">Rows that will not be emailed, and why</summary>
      <div className="mt-3 space-y-3">
        {counts.invalid > 0 && (
          <div>
            <div className="font-medium text-red-800">Not imported ({counts.invalid})</div>
            <ul className="mt-1 list-disc pl-5 text-xs text-gray-700">
              {invalid.map((x) => <li key={x.row}>Row {x.row}{x.email ? ` (${x.email})` : ''}: {x.problem}</li>)}
            </ul>
          </div>
        )}
        {counts.duplicates > 0 && (
          <div>
            <div className="font-medium text-gray-800">Repeated in the file ({counts.duplicates}; each address is used once)</div>
            <ul className="mt-1 list-disc pl-5 text-xs text-gray-700">
              {duplicates.map((x) => <li key={x.row}>Row {x.row}: {x.email} (first in row {x.first_row})</li>)}
            </ul>
          </div>
        )}
        {counts.blocked > 0 && (
          <div>
            <div className="font-medium text-amber-800">Stopped by earlier records ({counts.blocked})</div>
            <ul className="mt-1 list-disc pl-5 text-xs text-gray-700">
              {Object.entries(preview.blocked_by_kind).map(([k, v]) => <li key={k}>{v.label}: {v.count}</li>)}
            </ul>
            <ul className="mt-2 max-h-48 space-y-0.5 overflow-y-auto pl-5 text-xs text-gray-500">
              {blocked.map((x) => <li key={x.row}>Row {x.row}: {x.company} ({x.email}) — {x.reasons[0]}</li>)}
            </ul>
          </div>
        )}
      </div>
    </details>
  );
}

function Create({ upload, preview, mapping, separator, choices }) {
  const navigate = useNavigate();
  const operator = useOperator();
  const [name, setName] = useState(() => suggestName(upload.filename));
  const [from, setFrom] = useState(choices[0]?.campaign || '');
  const [touched, setTouched] = useState(false);
  useEffect(() => { // the list of earlier campaigns may arrive after this card
    if (!touched && !from && choices[0]) setFrom(choices[0].campaign);
  }, [choices, touched, from]);
  const [jobId, setJobId] = useState(null);
  const [error, setError] = useState(null);
  const key = useRef(requestKey()); // one key for this file and these choices: a double click is one campaign
  const busy = !!jobId;
  const job = useJob(jobId, (done) => {
    if (done.state === 'succeeded') navigate(`/campaigns/${encodeURIComponent(done.result.campaign)}`);
    else {
      setError({ message: done.error || 'The campaign was not created.' });
      setJobId(null);
      key.current = requestKey();
    }
  });
  const submit = async () => {
    setError(null);
    try {
      const started = await api.post('/mail-campaigns', { upload_id: upload.upload_id, campaign: name.trim(),
        template_from: from || null, mapping: Object.keys(chosenColumns(mapping)).length ? chosenColumns(mapping) : null,
        delimiter: separator,
        idempotency_key: key.current });
      setJobId(started.id);
    } catch (err) {
      setError(err);
    }
  };
  const usable = preview.counts.members > 0 && !preview.counts.over_limit;
  return (
    <Card className="space-y-4" data-testid="create-campaign">
      <CardTitle>Create the campaign</CardTitle>
      <OperatorPrompt />
      <div className="grid gap-3 md:grid-cols-2">
        <Field label="Campaign name" help="Letters, digits, dots and dashes; no spaces.">
          <Input value={name} maxLength={64} onChange={(e) => { setName(e.target.value); key.current = requestKey(); }} disabled={busy} />
        </Field>
        <Field label="Email text to start from" help="You can change it on the campaign page before starting.">
          <Select value={from} onChange={(e) => { setFrom(e.target.value); setTouched(true); key.current = requestKey(); }} disabled={busy}>
            {choices.map((c) => <option key={c.campaign} value={c.campaign}>Copy the email of {c.campaign}</option>)}
            <option value="">Write a new email</option>
          </Select>
        </Field>
      </div>
      <p className="text-sm text-gray-600">
        The campaign will contain the {preview.counts.members} contact(s) of this file
        {preview.counts.blocked ? `; ${preview.counts.blocked} of them are expected to be skipped by the checks above` : ''}.
        Nothing is sent until you press Start on the campaign page.
      </p>
      <ErrorBox error={error} />
      <Button disabled={!usable || busy || !operator || !/^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/.test(name.trim())} onClick={submit}>
        {busy ? 'Creating the campaign…' : 'Create campaign'}
      </Button>
      {busy && job?.logs?.length > 0 && <div className="text-xs text-gray-500">{plainMessage(job.logs[job.logs.length - 1].message)}</div>}
    </Card>
  );
}

export default function Uploads() {
  const campaigns = useResource('/mail-campaigns');
  const [upload, setUpload] = useState(null);
  const [preview, setPreview] = useState(null);
  const [mapping, setMapping] = useState({});
  const [separator, setSeparator] = useState(',');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);
  const choices = useMemo(() => campaigns.data?.template_choices || [], [campaigns.data]);

  const check = async (target, nextMapping = mapping, nextSeparator = separator) => {
    setBusy(true);
    setError(null);
    try {
      setPreview(await api.post(`/uploads/${target.upload_id}/preview`, {
        mapping: Object.keys(chosenColumns(nextMapping)).length ? chosenColumns(nextMapping) : null, delimiter: nextSeparator }));
    } catch (err) {
      setError(err);
    } finally {
      setBusy(false);
    }
  };
  const choose = async (file) => {
    setBusy(true);
    setError(null);
    setPreview(null);
    setMapping({});
    try {
      const stored = await api.upload(`/uploads?filename=${encodeURIComponent(file.name)}`, file);
      setUpload(stored);
      await check(stored, {}, separator);
    } catch (err) {
      setError(err);
      setBusy(false);
    }
  };
  const counts = preview?.counts;
  return (
    <Page title="CSV uploads" subtitle="Upload a contact list to make a new campaign from exactly those contacts.">
      <Card className="space-y-3">
        <FileUploadArea accept=".csv,text/csv" disabled={busy} onFile={choose}>
          {upload ? `${upload.filename} — choose another file` : 'Choose or drop a CSV file'}
        </FileUploadArea>
        <div className="text-xs text-gray-500">
          Needed: a business name and an email address per row. Used when present: contact name, industry, city, state,
          country, website and opening line. Saved from Excel or Google Sheets as CSV (UTF-8).
        </div>
        {upload && (
          <div className="flex flex-wrap items-end gap-3">
            <Field label="Columns separated by" className="w-48">
              <Select value={separator} onChange={(e) => { setSeparator(e.target.value); check(upload, mapping, e.target.value); }}>
                {SEPARATORS.map(([value, label]) => <option key={label} value={value}>{label}</option>)}
              </Select>
            </Field>
          </div>
        )}
        {busy && <div className="text-sm text-gray-500">Reading the file…</div>}
        <ErrorBox error={error} />
      </Card>

      {preview?.problem && <Note tone="danger">{preview.problem}</Note>}
      {preview?.needs_mapping && (
        <>
          <Mapping preview={preview} mapping={mapping} onChange={setMapping} />
          <Button onClick={() => check(upload)} disabled={busy}>Check the file again</Button>
        </>
      )}
      {counts && (
        <>
          <div className="flex flex-wrap gap-3" data-testid="upload-counts">
            <Count value={counts.usable} label="contacts to email" tone="ok" />
            <Count value={counts.known} label="already in your records (details updated from this file)" />
            <Count value={counts.duplicates} label="repeated addresses (used once)" tone={counts.duplicates ? 'warn' : undefined} />
            <Count value={counts.invalid} label="rows not usable" tone={counts.invalid ? 'bad' : undefined} />
            <Count value={counts.blocked} label="stopped: emailed before, opted out or outside your countries" tone={counts.blocked ? 'warn' : undefined} />
          </div>
          <p className="text-xs text-gray-500">
            These counts are a preview. Every contact is checked again when the campaign prepares it and right before each
            email is sent.
          </p>
          {counts.over_limit > 0 && (
            <Note tone="danger">A campaign holds at most {preview.limit} contacts; this file has {counts.members}. Split it into smaller files.</Note>
          )}
          <Card>
            <CardTitle>First rows</CardTitle>
            <div className="overflow-x-auto">
              <table className="w-full text-sm" data-testid="sample-rows">
                <thead className="text-left text-xs text-gray-500">
                  <tr><th className="p-2">Row</th><th className="p-2">Business</th><th className="p-2">Email</th><th className="p-2">Contact</th><th className="p-2">Industry</th><th className="p-2">Location</th></tr>
                </thead>
                <tbody>
                  {preview.sample.map((x) => (
                    <tr key={x.row} className="border-t border-gray-100">
                      <td className="p-2 text-gray-500">{x.row}</td><td className="p-2">{x.company}</td><td className="p-2">{x.email}</td>
                      <td className="p-2">{x.contact_name || '—'}</td><td className="p-2">{x.industry || '—'}</td><td className="p-2">{x.location || '—'}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </Card>
          <Problems preview={preview} />
          <Create key={`${upload.upload_id}:${separator}:${JSON.stringify(mapping)}`} upload={upload} preview={preview}
            mapping={mapping} separator={separator} choices={choices} />
        </>
      )}
    </Page>
  );
}
