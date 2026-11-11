import { Link } from 'react-router-dom';
import { Badge, Blockers, Empty, KeyValues, Note, Page, Resource, Stat, useResource, when } from '../components/common';
import { Card, CardTitle } from '../components/ui/Card';

// Stored contact records: "unknown" means no separate record, which a valid email address does not need.
const CONTACT_RECORD = { unknown: 'no separate record', eligible: 'permission recorded', held: 'do not contact' };

function count(map, key) {
  return (map || {})[key] || 0;
}

export default function Overview() {
  const resource = useResource('/overview', { interval: 30000 });
  return (
    <Resource resource={resource} what="Loading the ledger">
      {(o) => (
        <Page
          title="Overview"
          subtitle={`Mailer ledger ${o.ledger.split(/[\\/]/).slice(-3).join('/')} · refreshed every 30 s`}
        >
          <div className="flex flex-wrap gap-4">
            <Stat
              label="Mailer"
              value={o.paused ? 'Paused' : 'Not paused'}
              tone={o.paused ? 'warn' : 'ok'}
              hint={o.enabled ? 'A send run is open now' : 'No send run open'}
            />
            <Stat label="Mailbox reading" value={o.coverage_explained.label} hint={o.coverage_explained.meaning}
              tone={o.mailbox.coverage === 'fresh' ? 'ok' : 'warn'} />
            <Stat label="Sends left today (rolling 24 h)" value={o.quota.daily_remaining}
              hint={`limit ${o.limits.daily_limit}; ${o.quota.window_remaining} of ${o.limits.window_limit} in the current window`} />
            <Stat label="Accepted by Gmail API (all time)" value={count(o.totals.attempts, 'accepted')}
              hint="Not confirmed inbox delivery" />
          </div>

          <Card>
            <CardTitle>Mailbox-wide gates</CardTitle>
            <Blockers items={o.global_blockers_explained} empty="No mailbox-wide blocker right now. Every per-message gate still applies." />
            <p className="mt-3 text-xs text-gray-500">{o.delivery_note}</p>
          </Card>

          <div className="grid gap-6 lg:grid-cols-2">
            <Card>
              <CardTitle aside={<Link to="/campaigns" className="text-sm">All campaigns</Link>}>Commercial campaigns</CardTitle>
              {Object.keys(o.campaigns).length === 0 ? (
                <p className="text-sm text-gray-500">No registered commercial campaign.</p>
              ) : (
                <table className="data">
                  <thead>
                    <tr>
                      <th>Campaign</th>
                      <th>Messages by state</th>
                    </tr>
                  </thead>
                  <tbody>
                    {Object.entries(o.campaigns).map(([name, c]) => (
                      <tr key={name}>
                        <td>
                          <Link to={`/campaigns/${encodeURIComponent(name)}`}>{name}</Link>
                          <div className="text-xs text-gray-500">{c.configuration?.target_countries?.join(', ')}</div>
                        </td>
                        <td className="space-x-1 space-y-1">
                          {Object.entries(c.counts).map(([state, n]) => (
                            <Badge key={state} value={state} label={`${state.replaceAll('_', ' ')}: ${n}`} />
                          ))}
                          {Object.keys(c.counts).length === 0 && <span className="text-xs text-gray-400">no messages</span>}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              )}
            </Card>

            <Card>
              <CardTitle>Records</CardTitle>
              <KeyValues
                rows={[
                  ['Contacts', o.totals.leads],
                  ['Contact records', Object.entries(o.totals.eligibility).map(([k, v]) => `${CONTACT_RECORD[k] || k} ${v}`).join(' · ') || '—'],
                  ['Outbox', Object.entries(o.totals.outbox).map(([k, v]) => `${k} ${v}`).join(' · ') || 'empty'],
                  ['Send attempts', Object.entries(o.totals.attempts).map(([k, v]) => `${k} ${v}`).join(' · ') || 'none'],
                  ['Suppressions', o.stops.suppressions],
                  ['Contact holds', o.stops.contact_holds],
                  ['Captures', o.totals.captures],
                  ['Registered campaigns', o.totals.campaigns],
                  ['Saved mailbox events', Object.entries(o.mailbox_events.by_kind).map(([k, v]) => `${k} ${v}`).join(' · ') || 'none'],
                  ['Events awaiting review', o.mailbox_events.related_pending_review],
                  ['Last complete mailbox read', o.mailbox.last_poll_age_seconds == null ? 'never' : `${Math.round(o.mailbox.last_poll_age_seconds / 60)} min ago`],
                ]}
              />
            </Card>
          </div>

          <Card>
            <CardTitle>Recent ledger activity</CardTitle>
            {o.recent_log.length === 0 ? (
              <Empty>No ledger activity recorded.</Empty>
            ) : (
              <table className="data">
                <thead>
                  <tr>
                    <th>When</th>
                    <th>Event</th>
                    <th>Detail</th>
                  </tr>
                </thead>
                <tbody>
                  {o.recent_log.map((entry, i) => (
                    <tr key={i}>
                      <td className="whitespace-nowrap text-xs text-gray-500">{when(entry.created_at)}</td>
                      <td>
                        <Badge value={entry.kind} />
                      </td>
                      <td className="break-all font-mono text-xs text-gray-600">{JSON.stringify(entry.detail)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </Card>
          {o.session?.demo && <Note tone="warn">Demo data: these records are synthetic and Gmail is mocked.</Note>}
        </Page>
      )}
    </Resource>
  );
}
