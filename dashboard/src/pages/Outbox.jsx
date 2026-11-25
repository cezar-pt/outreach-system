import { Link } from 'react-router-dom';
import { Badge, Empty, Page, QueueState, Resource, useResource, when } from '../components/common';
import { Card } from '../components/ui/Card';

export default function Outbox() {
  const resource = useResource('/outbox');
  return (
    <Resource resource={resource} what="Loading the outbox">
      {({ messages, delivery_note }) => (
        <Page title="Outbox" subtitle="Every materialized message in the ledger, newest first. Send-queue states are the recorded gates; the exact content of a message is verified when you open it and again before it is sent.">
          {!messages.length ? <Empty>No message has been materialized yet. Approving a review batch creates them.</Empty> : (
            <Card className="overflow-auto">
              <table className="data">
                <thead>
                  <tr><th>Recipient</th><th>Campaign</th><th>Subject</th><th>Send queue</th><th>Attempts</th><th>Created</th></tr>
                </thead>
                <tbody>
                  {messages.map((m) => (
                    <tr key={m.id}>
                      <td><Link to={`/outbox/${m.id}`}>{m.recipient}</Link><div className="text-xs text-gray-500">{m.company}</div></td>
                      <td className="text-xs"><Link to={`/advanced/campaigns/${encodeURIComponent(m.campaign)}`}>{m.campaign}</Link></td>
                      <td className="max-w-xs text-sm">{m.subject}</td>
                      <td><QueueState item={m.queue} /></td>
                      <td className="space-y-1">
                        {m.attempts.length === 0 && <span className="text-xs text-gray-400">none</span>}
                        {m.attempts.map((a) => <div key={a.attempt_number}><Badge value={a.state} label={`#${a.attempt_number} ${a.display}`} /></div>)}
                      </td>
                      <td className="whitespace-nowrap text-xs text-gray-500">{when(m.created_at)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </Card>
          )}
          <p className="text-xs text-gray-500">{delivery_note}</p>
        </Page>
      )}
    </Resource>
  );
}
