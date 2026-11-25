import { Navigate, Route, Routes, useParams } from 'react-router-dom';
import Layout from './components/Layout';
import { Loading } from './components/common';
import { ConfirmProvider, NotifyProvider, SessionProvider, useSession } from './context';
import AiConcepts from './pages/AiConcepts';
import Campaign from './pages/Campaign';
import CampaignList from './pages/CampaignList';
import Concepts from './pages/Concepts';
import Drafts from './pages/Drafts';
import Evidence from './pages/Evidence';
import Inbox from './pages/Inbox';
import Jobs, { JobDetail } from './pages/Jobs';
import Login from './pages/Login';
import ManualCampaignDetail from './pages/ManualCampaignDetail';
import ManualCampaigns from './pages/ManualCampaigns';
import Message from './pages/Message';
import Outbox from './pages/Outbox';
import Settings from './pages/Settings';
import Setup from './pages/Setup';
import Signature from './pages/Signature';
import Uploads from './pages/Uploads';

// Old saved links of the earlier dashboard lead to the matching new view.
function ToCampaign() {
  const { name } = useParams();
  return <Navigate to={`/campaigns/${encodeURIComponent(name)}`} replace />;
}

// Only the page of the current route is mounted: pages that are not shown never fetch or poll.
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
        <Route path="/" element={<Navigate to="/campaigns" replace />} />
        <Route path="/login" element={<Navigate to="/campaigns" replace />} />
        {/* The three everyday sections */}
        <Route path="/uploads" element={<Uploads />} />
        <Route path="/campaigns" element={<CampaignList />} />
        <Route path="/campaigns/:name" element={<Campaign />} />
        <Route path="/signature" element={<Signature />} />
        {/* Settings and its secondary pages */}
        <Route path="/settings" element={<Settings />} />
        <Route path="/settings/setup" element={<Setup />} />
        <Route path="/settings/jobs" element={<Jobs />} />
        <Route path="/jobs/:id" element={<JobDetail />} />
        {/* Advanced tools (Settings → Advanced tools); optional, never in the main navigation */}
        <Route path="/inbox" element={<Inbox />} />
        <Route path="/ai-concepts" element={<AiConcepts />} />
        <Route path="/concepts" element={<Concepts />} />
        <Route path="/drafts" element={<Drafts />} />
        <Route path="/evidence" element={<Evidence />} />
        <Route path="/evidence/:id" element={<Evidence />} />
        <Route path="/outbox" element={<Outbox />} />
        <Route path="/outbox/:id" element={<Message />} />
        <Route path="/advanced/campaigns" element={<ManualCampaigns />} />
        <Route path="/advanced/campaigns/:name" element={<ManualCampaignDetail />} />
        {/* Earlier addresses */}
        <Route path="/overview" element={<Navigate to="/campaigns" replace />} />
        <Route path="/automation" element={<Navigate to="/campaigns" replace />} />
        <Route path="/automation/:name" element={<ToCampaign />} />
        <Route path="/leads" element={<Navigate to="/uploads" replace />} />
        <Route path="/senders" element={<Navigate to="/signature" replace />} />
        <Route path="/setup" element={<Navigate to="/settings/setup" replace />} />
        <Route path="/jobs" element={<Navigate to="/settings/jobs" replace />} />
        <Route path="*" element={<Navigate to="/campaigns" replace />} />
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
