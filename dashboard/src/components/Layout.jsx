// The brand accent is configurable, so on the dark sidebar it marks (badge, active bar) but never colors text.
// App shell adapted from Quickly frontend/src/components/Layout.jsx and components/ui/Sidebar.jsx
// (MIT, see THIRD_PARTY_NOTICES.md): fixed dark sidebar, collapsible, content column beside it.
import { useState } from 'react';
import { NavLink, useLocation } from 'react-router-dom';
import { useSession } from '../context';
import {
  AutoIcon, CampaignIcon, ConceptIcon, DesignIcon, DraftIcon, EvidenceIcon, FoldIcon, InboxIcon, JobsIcon, LeadsIcon, OutboxIcon, OverviewIcon,
  SenderIcon, SettingsIcon, SetupIcon, SignOutIcon,
} from './icons';

const links = [
  { to: '/', label: 'Overview', icon: OverviewIcon, end: true },
  { to: '/campaigns', label: 'Campaigns', icon: CampaignIcon },
  { to: '/automation', label: 'Automatic campaigns', icon: AutoIcon },
  { to: '/outbox', label: 'Outbox', icon: OutboxIcon },
  { to: '/leads', label: 'Contacts', icon: LeadsIcon },
  { to: '/evidence', label: 'Evidence', icon: EvidenceIcon },
  { to: '/ai-concepts', label: 'Proposal mockups', icon: DesignIcon },
  { to: '/concepts', label: 'Concepts & mockups', icon: ConceptIcon },
  { to: '/drafts', label: 'Emails', icon: DraftIcon },
  { to: '/inbox', label: 'Inbox', icon: InboxIcon },
  { to: '/jobs', label: 'Jobs', icon: JobsIcon },
  { to: '/senders', label: 'Senders', icon: SenderIcon },
  { to: '/setup', label: 'Setup', icon: SetupIcon },
  { to: '/settings', label: 'Settings', icon: SettingsIcon },
];

function initials(name) {
  return (name || 'O')
    .split(/\s+/)
    .filter(Boolean)
    .slice(0, 2)
    .map((w) => w[0].toUpperCase())
    .join('');
}

function NavItem({ to, label, icon: Icon, end, collapsed }) {
  const location = useLocation();
  return (
    <div className="group relative">
      <NavLink
        to={to}
        end={end}
        className={({ isActive }) =>
          'flex items-center whitespace-nowrap rounded px-2 py-2 no-underline transition-colors hover:no-underline ' +
          (isActive || (to === '/campaigns' && location.pathname.startsWith('/campaigns'))
            ? 'bg-gray-700 font-semibold text-white shadow-[inset_3px_0_0_rgb(var(--primary))]'
            : 'text-gray-300 hover:bg-gray-700/50')
        }
      >
        <span className="flex-shrink-0">
          <Icon />
        </span>
        {!collapsed && <span className="ml-2">{label}</span>}
      </NavLink>
      {collapsed && (
        <span className="pointer-events-none absolute left-full top-1/2 z-10 ml-2 -translate-y-1/2 whitespace-nowrap rounded bg-gray-700 px-2 py-1 text-xs text-white opacity-0 shadow-md transition-opacity group-hover:opacity-100">
          {label}
        </span>
      )}
    </div>
  );
}

export default function Layout({ children }) {
  const { session, signOut } = useSession();
  const [collapsed, setCollapsed] = useState(() => {
    // Narrow screens start with the icon-only sidebar so the content keeps its width.
    if (window.innerWidth < 768) return true;
    try {
      return localStorage.getItem('sidebarCollapsed') === 'true';
    } catch {
      return false;
    }
  });
  const toggle = () =>
    setCollapsed((value) => {
      try {
        localStorage.setItem('sidebarCollapsed', String(!value));
      } catch {
        /* storage unavailable: keep the in-memory choice */
      }
      return !value;
    });
  const brand = session?.brand;
  return (
    <div className="flex h-[100dvh] min-h-0 w-full overflow-hidden">
      <nav
        className={`fixed left-0 top-0 z-40 flex h-full flex-col bg-gray-800 p-3 text-gray-300 transition-[width] duration-200 ${collapsed ? 'w-16' : 'w-52'}`}
        aria-label="Main"
      >
        <div className={`mb-6 flex items-center gap-2 ${collapsed ? 'justify-center' : ''}`} title={brand?.name}>
          <span className="flex h-8 w-8 flex-shrink-0 items-center justify-center rounded-md bg-primary text-sm font-bold text-white">
            {initials(brand?.name)}
          </span>
          {!collapsed && (
            <span className="truncate text-base font-extrabold text-white">{brand?.name || 'Outreach'}</span>
          )}
        </div>
        <div className="flex flex-col gap-1">
          {links.map((link) => (
            <NavItem key={link.to} {...link} collapsed={collapsed} />
          ))}
        </div>
        <div className="mt-auto flex flex-col gap-2">
          {!collapsed && (
            <div className="rounded bg-gray-900/60 px-2 py-1.5 text-[11px] leading-snug text-gray-400">
              Sending {session?.sending_unlocked ? 'unlocked for this session' : 'locked'}
              {session?.demo && <div className="font-semibold text-amber-300">{typeof session.demo === 'string' ? 'Demo workspace' : 'Demo: synthetic data, mocked Gmail'}</div>}
            </div>
          )}
          <button
            type="button"
            onClick={signOut}
            className="flex items-center rounded px-2 py-2 text-gray-300 transition-colors hover:bg-gray-700/50"
          >
            <SignOutIcon />
            {!collapsed && <span className="ml-2">Sign out</span>}
          </button>
          <div className="mr-1 flex justify-end">
            <button
              type="button"
              onClick={toggle}
              className="text-gray-400 transition-transform hover:text-primary active:scale-90"
              aria-label={collapsed ? 'Expand sidebar' : 'Collapse sidebar'}
            >
              <FoldIcon size={22} className={collapsed ? 'rotate-180' : ''} />
            </button>
          </div>
        </div>
      </nav>
      <div
        className={`${collapsed ? 'ml-16' : 'ml-52'} flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden bg-gray-50 text-gray-900`}
      >
        {session?.demo && (
          <div className="bg-amber-100 px-4 py-1.5 text-center text-sm font-medium text-amber-900">
            {typeof session.demo === 'string' ? session.demo
              : 'Demo mode: synthetic records and a mocked Gmail mailbox. Nothing here is real data or real sending.'}
          </div>
        )}
        <main className="min-h-0 min-w-0 flex-1 overflow-y-auto">{children}</main>
      </div>
    </div>
  );
}
