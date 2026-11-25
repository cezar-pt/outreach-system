import { useEffect, useRef, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { AFTER_LOGIN } from '../api';
import { ErrorBox } from '../components/common';
import { Button } from '../components/ui/Button';
import { Field, Input } from '../components/ui/Field';
import { useSession } from '../context';

// The sign-in link printed by `python -m app dashboard` carries the token in the URL fragment,
// which the browser never sends to a server; it is exchanged once for an HttpOnly session cookie.
export default function Login() {
  const { signIn } = useSession();
  const navigate = useNavigate();
  const [token, setToken] = useState('');
  const [error, setError] = useState(null);
  const [busy, setBusy] = useState(false);
  const tried = useRef(false);

  const submit = async (value) => {
    setBusy(true);
    setError(null);
    try {
      await signIn(value);
      // Back to the page whose request found the session ended (kept by api.js), otherwise the overview.
      let next = '/';
      try {
        const saved = sessionStorage.getItem(AFTER_LOGIN);
        sessionStorage.removeItem(AFTER_LOGIN);
        if (saved && saved.startsWith('/') && !saved.startsWith('//') && !saved.startsWith('/login')) next = saved;
      } catch {
        /* storage unavailable */
      }
      navigate(next, { replace: true });
    } catch (e) {
      setError(e);
    } finally {
      setBusy(false);
    }
  };

  useEffect(() => {
    const match = window.location.hash.match(/token=([A-Za-z0-9_-]+)/);
    if (match && !tried.current) {
      tried.current = true;
      window.history.replaceState(null, '', '/login');
      submit(match[1]);
    }
  }, []); // eslint-disable-line react-hooks/exhaustive-deps

  return (
    <div className="flex min-h-screen items-center justify-center bg-gray-50 p-4">
      <form
        className="w-full max-w-md space-y-5 rounded-lg bg-white p-8 shadow"
        onSubmit={(e) => {
          e.preventDefault();
          submit(token.trim());
        }}
      >
        <div>
          <h1 className="text-2xl font-semibold">Outreach dashboard</h1>
          <p className="mt-2 text-sm text-gray-600">
            Open the private sign-in link printed by <code className="font-mono">python -m app dashboard</code>, or
            paste its token below. It is valid only while that process runs.
          </p>
        </div>
        <ErrorBox error={error} />
        <Field label="Sign-in token">
          <Input value={token} onChange={(e) => setToken(e.target.value)} autoComplete="off" spellCheck={false} />
        </Field>
        <Button type="submit" className="w-full" disabled={busy || !token.trim()}>
          {busy ? 'Signing in…' : 'Sign in'}
        </Button>
      </form>
    </div>
  );
}
