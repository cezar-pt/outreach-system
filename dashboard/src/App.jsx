import { Navigate, Route, Routes } from 'react-router-dom';
import Layout from './components/Layout';
import { Loading } from './components/common';
import { ConfirmProvider, NotifyProvider, SessionProvider, useSession } from './context';
import AiConcepts from './pages/AiConcepts';
import Automation from './pages/Automation';
import CampaignDetail from './pages/CampaignDetail';
import Concepts from './pages/Concepts';
import Campaigns from './pages/Campaigns';
import Drafts from './pages/Drafts';
import Evidence from './pages/Evidence';
import Inbox from './pages/Inbox';
import Jobs, { JobDetail } from './pages/Jobs';
import Leads from './pages/Leads';
import Login from './pages/Login';
import Message from './pages/Message';
import Outbox from './pages/Outbox';
import Overview from './pages/Overview';
import Senders from './pages/Senders';
import Settings from './pages/Settings';
import Setup from './pages/Setup';

function Routed() {
  const { session } = useSession();
  if (!session) return <Loading what="Connecting to the local dashboard" />;
  if (!session.authenticated) {
    return (
      <Routes>
        <Route path="*" element={<Login />} />
      </Routes>
    );
  }
  return (
    <Layout>
      <Routes>
        <Route path="/" element={<Overview />} />
        <Route path="/login" element={<Navigate to="/" replace />} />
        <Route path="/campaigns" element={<Campaigns />} />
        <Route path="/campaigns/:name" element={<CampaignDetail />} />
        <Route path="/outbox" element={<Outbox />} />
        <Route path="/outbox/:id" element={<Message />} />
        <Route path="/leads" element={<Leads />} />
        <Route path="/evidence" element={<Evidence />} />
        <Route path="/evidence/:id" element={<Evidence />} />
        <Route path="/drafts" element={<Drafts />} />
        <Route path="/automation" element={<Automation />} />
        <Route path="/ai-concepts" element={<AiConcepts />} />
        <Route path="/concepts" element={<Concepts />} />
        <Route path="/senders" element={<Senders />} />
        <Route path="/setup" element={<Setup />} />
        <Route path="/inbox" element={<Inbox />} />
        <Route path="/jobs" element={<Jobs />} />
        <Route path="/jobs/:id" element={<JobDetail />} />
        <Route path="/settings" element={<Settings />} />
        <Route path="*" element={<Navigate to="/" replace />} />
      </Routes>
    </Layout>
  );
}

export default function App() {
  return (
    <SessionProvider>
      <NotifyProvider>
        <ConfirmProvider>
          <Routed />
        </ConfirmProvider>
      </NotifyProvider>
    </SessionProvider>
  );
}
