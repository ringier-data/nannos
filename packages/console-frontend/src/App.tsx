import { Routes, Route, Navigate } from 'react-router';
import { useAuth } from './contexts/AuthContext';
import { LoginRequiredPage } from './pages/LoginRequiredPage';
import { LoggedOutPage } from './pages/LoggedOutPage';
import { SettingsPage } from './pages/SettingsPage';
import { DashboardLayout } from './layouts/DashboardLayout';
import { ChatPage } from './pages/ChatPage';
import { SubAgentsPage } from './pages/SubAgentsPage';
import { SubAgentCreatePage } from './pages/SubAgentCreatePage';
import { SubAgentDetailPage } from './pages/SubAgentDetailPage';
import { UsagePage } from './pages/UsagePage';
import { SchedulerPage } from './pages/SchedulerPage';
import { ConnectionsPage } from './pages/ConnectionsPage';
import { SchedulerJobDetailPage } from './pages/SchedulerJobDetailPage';
import { DeliveryChannelsPage } from './pages/DeliveryChannelsPage';
import { PlaybooksPage } from './pages/PlaybooksPage';
import { SkillRegistryPage } from './pages/SkillRegistryPage';
import { CatalogsPage } from './pages/CatalogsPage';
import { CatalogDetailPage } from './pages/CatalogDetailPage';
import { NotFoundPage } from './pages/NotFoundPage';
import { AdminRoute } from './components/AdminRoute';
import { GroupManagerRoute } from './components/GroupManagerRoute';
import { AnalyticsPage } from './pages/admin/AnalyticsPage';
import { UsersPage } from './pages/admin/UsersPage';
import { UserDetailPage } from './pages/admin/UserDetailPage';
import { GroupsPage } from './pages/admin/GroupsPage';
import { GroupDetailPage } from './pages/admin/GroupDetailPage';
import { AuditPage } from './pages/admin/AuditPage';
import { ToolActivityPage } from './pages/admin/ToolActivityPage';
import { RateCardsPage } from './pages/admin/RateCardsPage';
import { ModelGatewayPage } from './pages/admin/ModelGatewayPage';
import { BudgetGuardPage } from './pages/admin/BudgetGuardPage';
import { SystemStatusPage } from './pages/admin/SystemStatusPage';
import { BugReportsPage } from './pages/admin/BugReportsPage';
import { ScimTokensPage } from './pages/admin/ScimTokensPage';
import { ServiceAccountsPage } from './pages/admin/ServiceAccountsPage';
import { BrokerClientsPage } from './pages/admin/BrokerClientsPage';
import { ToolSetDetailPage } from './pages/admin/ToolSetDetailPage';
import { ToolSetsPage } from './pages/admin/ToolSetsPage';
import { OutboundScimPage } from './pages/admin/OutboundScimPage';
import { ToolRiskScoresPage } from './pages/admin/ToolRiskScoresPage';
import { McpServersPage } from './pages/admin/McpServersPage';
import { McpServerDetailPage } from './pages/admin/McpServerDetailPage';

function ProtectedRoute({ children }: { children: React.ReactNode }) {
  const { isAuthenticated, isLoading } = useAuth();

  if (isLoading) {
    return <div>Loading...</div>;
  }

  if (!isAuthenticated) {
    return <Navigate to="/login" replace />;
  }

  return <>{children}</>;
}

function App() {
  const { isAuthenticated, isLoading } = useAuth();

  if (isLoading) {
    return <div>Loading...</div>;
  }

  return (
    <Routes>
      <Route path="/login" element={isAuthenticated ? <Navigate to="/app" replace /> : <LoginRequiredPage />} />
      <Route path="/logged-out" element={<LoggedOutPage />} />
      <Route
        path="/app"
        element={
          <ProtectedRoute>
            <DashboardLayout />
          </ProtectedRoute>
        }
      >
        <Route index element={<SettingsPage />} />
        <Route path="chat" element={<ChatPage />} />
        <Route path="subagents" element={<SubAgentsPage />} />
        <Route path="subagents/new" element={<SubAgentCreatePage />} />
        <Route path="subagents/:id" element={<SubAgentDetailPage />} />
        <Route path="usage" element={<UsagePage />} />
        <Route path="scheduler" element={<SchedulerPage />} />
        {/* The create dialogs have addresses, so a link (or the assistant) can open them. */}
        <Route path="scheduler/new" element={<SchedulerPage create />} />
        <Route path="scheduler/:id" element={<SchedulerJobDetailPage />} />
        <Route path="catalogs" element={<CatalogsPage />} />
        <Route path="catalogs/new" element={<CatalogsPage create />} />
        <Route path="catalogs/:id" element={<CatalogDetailPage />} />
        <Route path="delivery-channels" element={<DeliveryChannelsPage />} />
        <Route path="connections" element={<ConnectionsPage />} />
        <Route path="playbooks" element={<PlaybooksPage />} />
        <Route path="skill-registry" element={<SkillRegistryPage />} />
        <Route
          path="groups"
          element={
            <GroupManagerRoute>
              <GroupsPage />
            </GroupManagerRoute>
          }
        />
        <Route
          path="groups/:id"
          element={
            <GroupManagerRoute>
              <GroupDetailPage />
            </GroupManagerRoute>
          }
        />
        <Route
          path="admin/analytics"
          element={
            <AdminRoute>
              <AnalyticsPage />
            </AdminRoute>
          }
        />
        <Route
          path="admin/users"
          element={
            <AdminRoute>
              <UsersPage />
            </AdminRoute>
          }
        />
        <Route
          path="admin/users/:id"
          element={
            <AdminRoute>
              <UserDetailPage />
            </AdminRoute>
          }
        />
        <Route
          path="admin/groups"
          element={
            <AdminRoute>
              <GroupsPage />
            </AdminRoute>
          }
        />
        <Route
          path="admin/groups/:id"
          element={
            <AdminRoute>
              <GroupDetailPage />
            </AdminRoute>
          }
        />
        <Route
          path="admin/audit"
          element={
            <AdminRoute>
              <AuditPage />
            </AdminRoute>
          }
        />
        <Route
          path="admin/tool-activity"
          element={
            <AdminRoute>
              <ToolActivityPage />
            </AdminRoute>
          }
        />
        <Route
          path="admin/rate-cards"
          element={
            <AdminRoute>
              <RateCardsPage />
            </AdminRoute>
          }
        />
        <Route
          path="admin/system-status"
          element={
            <AdminRoute>
              <SystemStatusPage />
            </AdminRoute>
          }
        />
        <Route
          path="admin/model-gateway"
          element={
            <AdminRoute>
              <ModelGatewayPage />
            </AdminRoute>
          }
        />
        <Route
          path="admin/budget-guard"
          element={
            <AdminRoute>
              <BudgetGuardPage />
            </AdminRoute>
          }
        />
        <Route
          path="admin/bug-reports"
          element={
            <AdminRoute>
              <BugReportsPage />
            </AdminRoute>
          }
        />
        <Route
          path="admin/scim-tokens"
          element={
            <AdminRoute>
              <ScimTokensPage />
            </AdminRoute>
          }
        />
        <Route
          path="admin/service-accounts"
          element={
            <AdminRoute>
              <ServiceAccountsPage />
            </AdminRoute>
          }
        />
        <Route
          path="admin/tool-sets"
          element={
            <AdminRoute>
              <ToolSetsPage />
            </AdminRoute>
          }
        />
        <Route
          path="admin/tool-sets/:id"
          element={
            <AdminRoute>
              <ToolSetDetailPage />
            </AdminRoute>
          }
        />
        <Route
          path="admin/broker-clients"
          element={
            <AdminRoute>
              <BrokerClientsPage />
            </AdminRoute>
          }
        />
        <Route
          path="admin/outbound-scim"
          element={
            <AdminRoute>
              <OutboundScimPage />
            </AdminRoute>
          }
        />
        <Route
          path="admin/tool-risk-scores"
          element={
            <AdminRoute>
              <ToolRiskScoresPage />
            </AdminRoute>
          }
        />
        <Route
          path="admin/mcp-servers"
          element={
            <AdminRoute>
              <McpServersPage />
            </AdminRoute>
          }
        />
        <Route
          path="admin/mcp-servers/:name"
          element={
            <AdminRoute>
              <McpServerDetailPage />
            </AdminRoute>
          }
        />
        <Route path="*" element={<NotFoundPage />} />
      </Route>
      <Route path="*" element={<Navigate to="/app" replace />} />
    </Routes>
  );
}

export default App;
