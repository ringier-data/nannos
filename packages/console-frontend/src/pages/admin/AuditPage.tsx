import { useState } from 'react';
import { useQuery, keepPreviousData } from '@tanstack/react-query';
import { Search, Calendar } from 'lucide-react';
import { listAuditLogsApiV1AdminAuditLogsGetOptions } from '@/api/generated/@tanstack/react-query.gen';
import type { AuditAction, AuditEntityType } from '@/api/generated';
import { Input } from '@/components/ui/input';
import { Badge } from '@/components/ui/badge';
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table';
import { TableRowsSkeleton } from '@/components/skeletons';
import { TableEmptyRow } from '@/components/EmptyState';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import { Pagination } from '@/components/admin/Pagination';
import { AuditDiffViewer } from '@/components/admin/AuditDiffViewer';
import { useDebouncedValue } from '@/hooks/use-debounced-value';

const actionColors: Record<AuditAction, 'default' | 'secondary' | 'destructive' | 'outline'> = {
  create: 'default',
  update: 'secondary',
  delete: 'destructive',
  approve: 'default',
  reject: 'destructive',
  assign: 'secondary',
  unassign: 'outline',
  admin_mode_activated: 'default',
  submit_for_approval: 'secondary',
  activate: 'default',
  deactivate: 'outline',
  set_default: 'secondary',
  revert: 'outline',
  permission_update: 'secondary',
  impersonation_start: 'default',
  impersonation_end: 'outline',
  revoke: 'destructive',
  suspend: 'destructive',
  unsuspend: 'default',
  subscribe: 'default',
  unsubscribe: 'outline',
  reset_overrides: 'secondary',
  connect: 'default',
  disconnect: 'outline',
  token_read: 'secondary',
  rotate: 'secondary',
  tool_call: 'secondary',
  read: 'outline',
};

const entityTypeLabels: Record<AuditEntityType, string> = {
  user: 'User',
  group: 'Group',
  sub_agent: 'Sub-Agent',
  session: 'Session',
  secret: 'Secret',
  rate_card: 'Rate Card',
  scheduled_job: 'Scheduled Job',
  scheduled_job_subscription: 'Scheduled Job Subscription',
  delivery_channel: 'Delivery Channel',
  catalog: 'Catalog',
  bug_report: 'Bug Report',
  scim_token: 'SCIM Token',
  outbound_scim_endpoint: 'Outbound SCIM Endpoint',
  skill: 'Skill',
  tool_risk_score: 'Tool Risk Score',
  model_default: 'Model Default',
  budget_setting: 'Budget Setting',
  voice_session: 'Voice Session',
  broker_client: 'Broker Client',
  connection_server: 'Connection Server',
  user_connection: 'User Connection',
  tool_server_grant: 'Tool Server Grant',
  gateway_key: 'Tool Gateway Key',
  mcp_content_logging: 'MCP Content Logging',
  front_door_profile: 'Front Door Profile (retired)',
  front_door_client: 'Front Door Client',
  service_account: 'Service Account',
  resource_grant: 'Resource Grant',
  api_request: 'API Request',
};

export function AuditPage() {
  const [page, setPage] = useState(1);
  const [entityType, setEntityType] = useState<AuditEntityType | 'all'>('all');
  const [action, setAction] = useState<AuditAction | 'all'>('all');
  const [search, setSearch] = useState('');
  const debouncedSearch = useDebouncedValue(search);
  const [fromDate, setFromDate] = useState('');
  const [toDate, setToDate] = useState('');

  const limit = 50;

  const { data: logsData, isLoading, isFetching } = useQuery({
    ...listAuditLogsApiV1AdminAuditLogsGetOptions({
      query: {
        page,
        limit,
        entity_type: entityType !== 'all' ? entityType : undefined,
        action: action !== 'all' ? action : undefined,
        // Supersedes the exact-match actor ID box: it matches the actor sub as a
        // substring, plus the actor's name/email and the entity ID.
        search: debouncedSearch || undefined,
        from_date: fromDate || undefined,
        to_date: toDate || undefined,
      },
    }),
    placeholderData: keepPreviousData,
  });

  const logs = logsData?.data ?? [];
  const meta = logsData?.meta ?? { page: 1, limit: 50, total: 0 };

  return (
    <div className="space-y-6 p-4">
      <div>
        <h1 className="text-2xl font-bold tracking-tight">Audit Logs</h1>
        <p className="text-muted-foreground">Track changes and actions across the system</p>
      </div>

      <div className="flex flex-wrap items-center gap-4">
        <Select
          value={entityType}
          onValueChange={(value) => {
            setEntityType(value as AuditEntityType | 'all');
            setPage(1);
          }}
        >
          <SelectTrigger className="w-[150px]">
            <SelectValue placeholder="Entity Type" />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value="all">All Types</SelectItem>
            <SelectItem value="user">User</SelectItem>
            <SelectItem value="group">Group</SelectItem>
            <SelectItem value="sub_agent">Sub-Agent</SelectItem>
            <SelectItem value="session">Session</SelectItem>
            <SelectItem value="secret">Secret</SelectItem>
          </SelectContent>
        </Select>

        <Select
          value={action}
          onValueChange={(value) => {
            setAction(value as AuditAction | 'all');
            setPage(1);
          }}
        >
          <SelectTrigger className="w-[150px]">
            <SelectValue placeholder="Action" />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value="all">All Actions</SelectItem>
            <SelectItem value="create">Create</SelectItem>
            <SelectItem value="update">Update</SelectItem>
            <SelectItem value="delete">Delete</SelectItem>
            <SelectItem value="approve">Approve</SelectItem>
            <SelectItem value="reject">Reject</SelectItem>
            <SelectItem value="assign">Assign</SelectItem>
            <SelectItem value="unassign">Unassign</SelectItem>
            <SelectItem value="submit_for_approval">Submit for Approval</SelectItem>
            <SelectItem value="activate">Activate</SelectItem>
            <SelectItem value="deactivate">Deactivate</SelectItem>
            <SelectItem value="set_default">Set Default</SelectItem>
            <SelectItem value="revert">Revert</SelectItem>
            <SelectItem value="permission_update">Permission Update</SelectItem>
            <SelectItem value="admin_mode_activated">Admin Mode Activated</SelectItem>
          </SelectContent>
        </Select>

        <div className="relative">
          <Search className="absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-muted-foreground" />
          <Input
            placeholder="Search actor or entity ID..."
            value={search}
            onChange={(e) => {
              setSearch(e.target.value);
              setPage(1);
            }}
            className="pl-9 w-[260px]"
          />
        </div>

        <div className="flex items-center gap-2">
          <Calendar className="h-4 w-4 text-muted-foreground" />
          <Input
            type="date"
            value={fromDate}
            onChange={(e) => {
              setFromDate(e.target.value);
              setPage(1);
            }}
            className="w-[150px]"
          />
          <span className="text-muted-foreground">to</span>
          <Input
            type="date"
            value={toDate}
            onChange={(e) => {
              setToDate(e.target.value);
              setPage(1);
            }}
            className="w-[150px]"
          />
        </div>
      </div>

      <div className={`border rounded-lg transition-opacity ${isFetching && !isLoading ? 'opacity-60' : ''}`}>
        <Table>
          <TableHeader>
            <TableRow>
              <TableHead>Timestamp</TableHead>
              <TableHead>Actor</TableHead>
              <TableHead>Entity</TableHead>
              <TableHead>Action</TableHead>
              <TableHead>Changes</TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {isLoading ? (
              <TableRowsSkeleton columns={5} />
            ) : logs.length === 0 ? (
              <TableEmptyRow colSpan={5} title="No audit logs found" />
            ) : (
              logs.map((log) => (
                <TableRow key={log.id}>
                  <TableCell className="whitespace-nowrap">
                    {log.created_at
                      ? new Date(log.created_at).toLocaleString()
                      : '-'}
                  </TableCell>
                  <TableCell className="font-mono text-sm">
                    {log.actor_sub.length > 20
                      ? `${log.actor_sub.substring(0, 20)}...`
                      : log.actor_sub}
                  </TableCell>
                  <TableCell>
                    <div className="flex items-center gap-2">
                      <Badge variant="outline">
                        {entityTypeLabels[log.entity_type]}
                      </Badge>
                      <span className="font-mono text-sm text-muted-foreground">
                        {log.entity_id}
                      </span>
                    </div>
                  </TableCell>
                  <TableCell>
                    <Badge variant={actionColors[log.action]}>
                      {log.action}
                    </Badge>
                  </TableCell>
                  <TableCell className="min-w-[300px]">
                    <AuditDiffViewer changes={log.changes || {}} />
                  </TableCell>
                </TableRow>
              ))
            )}
          </TableBody>
        </Table>
      </div>

      <Pagination
        page={meta.page}
        limit={meta.limit}
        total={meta.total}
        onPageChange={setPage}
      />
    </div>
  );
}
