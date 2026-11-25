// Campaigns: one list with the counts that matter and when the next email goes (or what the campaign waits for).
// Recorded state only: the list never verifies messages; every send checks its own message and every gate.
import { useState } from 'react';
import { Link, useNavigate } from 'react-router-dom';
import { Badge, Menu, MenuItem, Note, Page, Resource, useResource } from '../components/common';
import DeleteCampaign from '../components/DeleteCampaign';
import { Button } from '../components/ui/Button';
import { Card } from '../components/ui/Card';

export const STATUS_BADGE = { draft: 'draft', running: 'running', paused: 'held', completed: 'accepted', attention: 'failed',
  deleting: 'cancelled' };

export function Connection({ data }) {
  const notes = [];
  if (!data.sending_unlocked) notes.push(['Sending is locked in this dashboard session (preparation still runs). Restart it with sending enabled: launcher Stop, then Start.', null]);
  if (!data.gmail?.ready) notes.push([data.gmail?.reason || 'Gmail is not connected.', 'Reconnect Gmail in Settings']);
  if (!notes.length) return null;
  return (
    <Note tone="warn" data-testid="connection-note">
      {notes.map(([text, action]) => (
        <div key={text}>{text}{action && <> <Link to="/settings" className="font-medium">{action}</Link></>}</div>
      ))}
    </Note>
  );
}

export default function CampaignList() {
  const resource = useResource('/mail-campaigns', { interval: 5000 });
  const navigate = useNavigate();
  const [deleting, setDeleting] = useState(null);
  return (
    <Page title="Campaigns" actions={<Button as={Link} to="/uploads">Upload CSV</Button>}>
      <Resource resource={resource} what="Loading campaigns">
        {(data) => (
          <div className="space-y-4">
            <Connection data={data} />
            {data.campaigns.length === 0 ? (
              <Card className="space-y-3 text-center" data-testid="no-campaigns">
                <p className="text-gray-700">No campaigns yet. Upload a CSV with your contacts to create the first one.</p>
                <div><Button as={Link} to="/uploads">Upload CSV</Button></div>
              </Card>
            ) : (
              <Card className="overflow-x-auto p-0">
                <table className="w-full text-sm" data-testid="campaign-list">
                  <thead className="text-left text-xs text-gray-500">
                    <tr>
                      <th className="p-3">Campaign</th><th className="p-3">Status</th><th className="p-3 text-right">Total</th>
                      <th className="p-3 text-right">Preparing</th><th className="p-3 text-right">Ready</th>
                      <th className="p-3 text-right">Sent</th><th className="p-3 text-right">Skipped</th>
                      <th className="p-3">Next</th><th className="p-3" />
                    </tr>
                  </thead>
                  <tbody>
                    {data.campaigns.map((c) => (
                      <tr key={c.campaign} className="border-t border-gray-100 align-top" data-testid="campaign-row">
                        <td className="p-3 font-medium">
                          {c.status === 'deleting' ? c.campaign : <Link to={`/campaigns/${encodeURIComponent(c.campaign)}`}>{c.campaign}</Link>}
                          {c.mode === 'ai_mockups' && <div className="text-xs font-normal text-gray-500">{c.mode_label}</div>}
                        </td>
                        <td className="p-3"><Badge value={STATUS_BADGE[c.status]} label={c.status_label} /></td>
                        {['total', 'preparing', 'ready', 'sent', 'skipped'].map((k) => (
                          <td key={k} className="p-3 text-right tabular-nums">{c.counts ? c.counts[k] : '—'}</td>
                        ))}
                        <td className="max-w-xs p-3 text-xs text-gray-600">
                          {c.attention ? <span className="text-red-700">{c.attention}</span> : c.waiting || '—'}
                        </td>
                        <td className="p-3 text-right">
                          {c.status !== 'deleting' && (
                            <Menu label="⋯">
                              <MenuItem onClick={() => navigate(`/campaigns/${encodeURIComponent(c.campaign)}`)}>Open</MenuItem>
                              <MenuItem danger onClick={() => setDeleting(c.campaign)}>Delete campaign…</MenuItem>
                            </Menu>
                          )}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </Card>
            )}
          </div>
        )}
      </Resource>
      {deleting && <DeleteCampaign campaign={deleting} onClose={() => setDeleting(null)}
        onDeleted={() => { setDeleting(null); resource.reload(); }} />}
    </Page>
  );
}
