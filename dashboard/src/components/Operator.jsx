// The name recorded with campaign actions (create, start, pause, delete, email and signature changes). It is asked
// once and saved under Settings, so ordinary controls never ask for it again.
import { useState } from 'react';
import { api } from '../api';
import { useSession } from '../context';
import { ErrorBox, Note } from './common';
import { Button } from './ui/Button';
import { Input } from './ui/Field';

export function useOperator() {
  const { session } = useSession();
  return session?.operator || '';
}

export function OperatorPrompt({ className }) {
  const { session, refresh } = useSession();
  const [name, setName] = useState('');
  const [error, setError] = useState(null);
  if (session?.operator) return null;
  const save = async () => {
    setError(null);
    try {
      await api.put('/config/dashboard', { operator: name.trim() });
      await refresh();
    } catch (err) {
      setError(err);
    }
  };
  return (
    <Note className={className} data-testid="operator-prompt">
      <div className="mb-2">Enter your name once. It is recorded with campaign actions (you can change it under Settings).</div>
      <div className="flex flex-wrap gap-2">
        <Input className="h-9 w-64" value={name} maxLength={120} placeholder="Your name" onChange={(e) => setName(e.target.value)} />
        <Button size="sm" disabled={name.trim().length < 2} onClick={save}>Save name</Button>
      </div>
      <ErrorBox error={error} className="mt-2" />
    </Note>
  );
}
