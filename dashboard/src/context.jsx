// Session, toast and confirmation providers. The toast and confirm patterns follow Quickly's
// NotificationContext and ConfirmContext (MIT, see THIRD_PARTY_NOTICES.md).
import { createContext, useCallback, useContext, useEffect, useRef, useState } from 'react';
import { api, setCsrf } from './api';
import { Button } from './components/ui/Button';
import { forgetCachedReads } from './components/common';
import { Input } from './components/ui/Field';

const SessionContext = createContext(null);
const NotifyContext = createContext(null);
const ConfirmContext = createContext(null);

const DEFAULT_PRIMARY = '20 184 166'; // teal, as in Quickly

function applyBrand(brand) {
  const hex = brand?.accent;
  const value = /^#[0-9a-f]{6}$/i.test(hex || '')
    ? [1, 3, 5].map((i) => parseInt(hex.slice(i, i + 2), 16)).join(' ')
    : DEFAULT_PRIMARY;
  document.documentElement.style.setProperty('--primary', value);
  document.title = brand?.configured ? `${brand.name} · Outreach dashboard` : 'Outreach dashboard';
}

export function SessionProvider({ children }) {
  const [session, setSession] = useState(null);
  const refresh = useCallback(async () => {
    try {
      const value = await api.get('/session');
      setCsrf(value.csrf);
      applyBrand(value.brand);
      setSession(value);
      return value;
    } catch (error) {
      setSession({ authenticated: false, error: error.message });
      return null;
    }
  }, []);
  useEffect(() => {
    applyBrand(null);
    refresh();
  }, [refresh]);
  const signIn = useCallback(async (token) => {
    const value = await api.post('/session', { token });
    setCsrf(value.csrf);
    applyBrand(value.brand);
    setSession(value);
  }, []);
  const signOut = useCallback(async () => {
    await api.del('/session').catch(() => {});
    forgetCachedReads();
    setCsrf(null);
    setSession({ authenticated: false });
  }, []);
  return (
    <SessionContext.Provider value={{ session, refresh, signIn, signOut }}>{children}</SessionContext.Provider>
  );
}

export const useSession = () => useContext(SessionContext);

export function NotifyProvider({ children }) {
  const [notes, setNotes] = useState([]);
  const add = useCallback((note) => {
    const id = Math.random().toString(36).slice(2);
    setNotes((current) => [...current, { id, ...note }]);
    setTimeout(() => setNotes((current) => current.filter((x) => x.id !== id)), note.duration || 5000);
  }, []);
  return (
    <NotifyContext.Provider value={add}>
      {children}
      <div className="fixed right-4 top-4 z-50 flex max-w-sm flex-col gap-2" role="status" aria-live="polite">
        {notes.map((n) => (
          <div
            key={n.id}
            className={`rounded px-4 py-2 text-sm shadow ${n.type === 'error' ? 'bg-red-600 text-white' : 'bg-green-600 text-white'}`}
          >
            {n.message}
          </div>
        ))}
      </div>
    </NotifyContext.Provider>
  );
}

export const useNotify = () => useContext(NotifyContext);

// confirm({title, message, confirmLabel, destructive, typed}) resolves true/false. With `typed`,
// the operator must type that exact text (for example a campaign name) before confirming.
export function ConfirmProvider({ children }) {
  const [dialog, setDialog] = useState(null);
  const [typed, setTyped] = useState('');
  const resolver = useRef(null);
  const confirm = useCallback((options) => {
    setTyped('');
    setDialog(typeof options === 'string' ? { message: options } : options);
    return new Promise((resolve) => {
      resolver.current = resolve;
    });
  }, []);
  const close = (result) => {
    resolver.current?.(result);
    resolver.current = null;
    setDialog(null);
  };
  useEffect(() => {
    if (!dialog) return undefined;
    const onKey = (e) => e.key === 'Escape' && close(false);
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [dialog]); // eslint-disable-line react-hooks/exhaustive-deps
  const blocked = dialog?.typed && typed !== dialog.typed;
  return (
    <ConfirmContext.Provider value={confirm}>
      {children}
      {dialog && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4" role="dialog" aria-modal="true">
          <div className="w-full max-w-md rounded-xl bg-white p-6 shadow-lg">
            {dialog.title && <h2 className="mb-2 text-lg font-semibold">{dialog.title}</h2>}
            <div className="mb-4 space-y-2 break-words text-sm text-gray-700">{dialog.message}</div>
            {dialog.typed && (
              <label className="mb-4 block text-sm">
                <span className="mb-1 block text-gray-700">
                  Type <span className="font-mono font-semibold">{dialog.typed}</span> to confirm
                </span>
                <Input autoFocus value={typed} onChange={(e) => setTyped(e.target.value)} />
              </label>
            )}
            <div className="flex justify-end gap-2">
              <Button variant="outline" size="sm" onClick={() => close(false)}>
                Cancel
              </Button>
              <Button
                variant={dialog.destructive ? 'destructive' : 'default'}
                size="sm"
                disabled={blocked}
                onClick={() => close(true)}
              >
                {dialog.confirmLabel || 'Confirm'}
              </Button>
            </div>
          </div>
        </div>
      )}
    </ConfirmContext.Provider>
  );
}

export const useConfirm = () => useContext(ConfirmContext);
