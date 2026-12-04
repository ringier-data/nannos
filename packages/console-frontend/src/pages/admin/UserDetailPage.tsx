import { useState } from 'react';
import { useParams, useNavigate } from 'react-router';
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import { SearchableSelect } from '@/components/SearchableSelect';
import { ArrowLeft, UserCheck, UserX, Trash2, Plus, X, UserCog } from 'lucide-react';
import { toast } from 'sonner';
import {
  getUserApiV1AdminUsersUserIdGetOptions,
  updateUserStatusApiV1AdminUsersUserIdStatusPutMutation,
  updateUserGroupsApiV1AdminUsersUserIdGroupsPutMutation,
  updateUserApiV1AdminUsersUserIdPatchMutation,
  updateUserRoleApiV1AdminUsersUserIdRolePutMutation,
  listGroupsApiV1AdminGroupsGetOptions,
  updateUserGroupRoleApiV1AdminUsersUserIdGroupsGroupIdRolePutMutation,
} from '@/api/generated/@tanstack/react-query.gen';
import type { UserStatus, OperationEnum, UserRole } from '@/api/generated';
import { Button } from '@/components/ui/button';
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card';
import { UserEffectiveAccessCard } from '@/components/admin/UserEffectiveAccessCard';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import { Skeleton } from '@/components/ui/skeleton';
import { Switch } from '@/components/ui/switch';
import { Label } from '@/components/ui/label';
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from '@/components/ui/popover';
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table';
import { UserStatusBadge } from '@/components/admin/UserStatusBadge';
import { UserOnboardingBadge } from '@/components/admin/UserOnboardingBadge';
import { OnboardingIssuesCard } from '@/components/admin/OnboardingIssuesCard';
import { ConfirmDialog } from '@/components/admin/ConfirmDialog';
import { useAuth } from '@/contexts/AuthContext';

type GroupRole = 'read' | 'write' | 'manager';

export function UserDetailPage() {
  const { id } = useParams<{ id: string }>();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const { user: currentUser, adminMode, startImpersonation } = useAuth();
  const [confirmDialog, setConfirmDialog] = useState<{
    open: boolean;
    title: string;
    description: string;
    status: UserStatus;
  } | null>(null);
  const [selectedGroupToAdd, setSelectedGroupToAdd] = useState<string>('');
  const [groupSearch, setGroupSearch] = useState('');
  const [selectedRole, setSelectedRole] = useState<GroupRole>('read');
  const [editingRoleGroupId, setEditingRoleGroupId] = useState<number | null>(null);

  const { data: userData, isLoading } = useQuery({
    ...getUserApiV1AdminUsersUserIdGetOptions({
      path: { user_id: id! },
    }),
    enabled: !!id,
  });

  // Server-side search: a fixed slab of groups filtered in the browser cannot
  // reach anything past the slab.
  const { data: allGroupsData, isLoading: groupsLoading } = useQuery({
    ...listGroupsApiV1AdminGroupsGetOptions({
      query: {
        limit: 20,
        search: groupSearch || undefined,
        // Server-side, or a 20-row page of groups the user is already in reads
        // as "No available groups" while addable ones sit past it — and `total`
        // would count groups that cannot be picked.
        exclude_user_id: id,
      },
    }),
    enabled: !!id,
  });

  const statusMutation = useMutation({
    ...updateUserStatusApiV1AdminUsersUserIdStatusPutMutation(),
    onSuccess: () => {
      toast.success('User status updated');
      queryClient.invalidateQueries({ queryKey: ['getUserApiV1AdminUsersUserIdGet'] });
      queryClient.invalidateQueries({ queryKey: ['listUsersApiV1AdminUsersGet'] });
    },
    onError: () => {
      toast.error('Failed to update user status');
    },
  });

  const groupsMutation = useMutation({
    ...updateUserGroupsApiV1AdminUsersUserIdGroupsPutMutation(),
    onSuccess: () => {
      toast.success('User groups updated');
      queryClient.invalidateQueries({ 
        queryKey: getUserApiV1AdminUsersUserIdGetOptions({
          path: { user_id: id! },
        }).queryKey
      });
      queryClient.invalidateQueries({ queryKey: ['listUsersApiV1AdminUsersGet'] });
    },
    onError: () => {
      toast.error('Failed to update user groups');
    },
  });

  const groupRoleMutation = useMutation({
    ...updateUserGroupRoleApiV1AdminUsersUserIdGroupsGroupIdRolePutMutation(),
    onSuccess: () => {
      toast.success('Group role updated');
      setEditingRoleGroupId(null);
      queryClient.invalidateQueries({ 
        queryKey: getUserApiV1AdminUsersUserIdGetOptions({
          path: { user_id: id! },
        }).queryKey
      });
      queryClient.invalidateQueries({ queryKey: ['listUsersApiV1AdminUsersGet'] });
    },
    onError: () => {
      toast.error('Failed to update group role');
    },
  });

  const adminUpdateMutation = useMutation({
    ...updateUserApiV1AdminUsersUserIdPatchMutation(),
    onMutate: async (variables) => {
      await queryClient.cancelQueries({ 
        queryKey: getUserApiV1AdminUsersUserIdGetOptions({
          path: { user_id: id! },
        }).queryKey
      });

      const previousUser = queryClient.getQueryData(
        getUserApiV1AdminUsersUserIdGetOptions({
          path: { user_id: id! },
        }).queryKey
      );

      queryClient.setQueryData(
        getUserApiV1AdminUsersUserIdGetOptions({
          path: { user_id: id! },
        }).queryKey,
        (old: any) => {
          if (!old?.data) return old;
          return {
            ...old,
            data: {
              ...old.data,
              ...variables.body,
            },
          };
        }
      );

      return { previousUser };
    },
    onSuccess: () => {
      toast.success('User updated');
      queryClient.invalidateQueries({ queryKey: ['getUserApiV1AdminUsersUserIdGet'] });
      queryClient.invalidateQueries({ queryKey: ['listUsersApiV1AdminUsersGet'] });
    },
    onError: (_error, _variables, context) => {
      toast.error('Failed to update user');
      if (context?.previousUser) {
        queryClient.setQueryData(
          getUserApiV1AdminUsersUserIdGetOptions({
            path: { user_id: id! },
          }).queryKey,
          context.previousUser
        );
      }
    },
  });

  const roleMutation = useMutation({
    ...updateUserRoleApiV1AdminUsersUserIdRolePutMutation(),
    onSuccess: () => {
      toast.success('User role updated');
      queryClient.invalidateQueries({ 
        queryKey: getUserApiV1AdminUsersUserIdGetOptions({
          path: { user_id: id! },
        }).queryKey
      });
      queryClient.invalidateQueries({ queryKey: ['listUsersApiV1AdminUsersGet'] });
    },
    onError: () => {
      toast.error('Failed to update user role');
    },
  });

  const user = userData?.data;
  // Already excludes the user's own groups server-side, so the rows and the
  // total agree on what is actually addable.
  const availableGroups = allGroupsData?.data ?? [];
  const groupsTotal = allGroupsData?.meta?.total ?? availableGroups.length;
  const isViewingSelf = currentUser?.id === id;

  const handleStatusChange = (status: UserStatus) => {
    const statusLabels: Record<UserStatus, string> = {
      active: 'activate',
      suspended: 'suspend',
      deleted: 'delete',
    };
    setConfirmDialog({
      open: true,
      title: `${statusLabels[status].charAt(0).toUpperCase() + statusLabels[status].slice(1)} User`,
      description: `Are you sure you want to ${statusLabels[status]} this user?`,
      status,
    });
  };

  const executeStatusChange = () => {
    if (!confirmDialog || !id) return;
    statusMutation.mutate({
      path: { user_id: id },
      body: { status: confirmDialog.status },
    });
    setConfirmDialog(null);
  };

  const handleAddGroup = () => {
    if (!selectedGroupToAdd || !id) return;
    const groupId = parseInt(selectedGroupToAdd);
    groupsMutation.mutate({
      path: { user_id: id },
      body: {
        group_ids: [groupId],
        operation: 'add' as OperationEnum,
        role: selectedRole,
      },
    });
    setSelectedGroupToAdd('');
    setSelectedRole('read');
  };

  const handleUpdateGroupRole = (groupId: number, newRole: GroupRole) => {
    if (!id) return;
    groupRoleMutation.mutate({
      path: { user_id: id, group_id: groupId },
      body: { role: newRole },
    });
  };

  const handleRemoveGroup = (groupId: number) => {
    if (!id) return;
    groupsMutation.mutate({
      path: { user_id: id },
      body: {
        group_ids: [groupId],
        operation: 'remove' as OperationEnum,
        role: 'read',
      },
    });
  };

  const handleImpersonate = async () => {
    if (!adminMode) {
      toast.error('Admin mode must be enabled to impersonate users');
      return;
    }
    
    if (!user) return;
    
    try {
      await startImpersonation(user.id);
      toast.success(`Now impersonating ${user.email}`);
    } catch (error) {
      toast.error((error as Error).message || 'Failed to start impersonation');
    }
  };

  if (isLoading) {
    return (
      <div className="space-y-6 p-4">
        <Skeleton className="h-8 w-48" />
        <Skeleton className="h-64 w-full" />
      </div>
    );
  }

  if (!user) {
    return (
      <div className="text-center py-12 p-4">
        <p className="text-muted-foreground">User not found</p>
        <Button variant="link" onClick={() => navigate('/app/admin/users')}>
          Back to Users
        </Button>
      </div>
    );
  }

  return (
    <div className="space-y-6 p-4">
      <div className="flex items-center gap-4">
        <Button variant="ghost" size="icon" onClick={() => navigate('/app/admin/users')}>
          <ArrowLeft className="h-4 w-4" />
        </Button>
        <div className="flex-1">
          <h1 className="text-2xl font-bold tracking-tight">
            {user.first_name} {user.last_name}
          </h1>
          <p className="text-muted-foreground">{user.email}</p>
        </div>
        <Button
          variant="outline"
          onClick={handleImpersonate}
          disabled={!adminMode || isViewingSelf}
        >
          <UserCog className="h-4 w-4 mr-2" />
          Impersonate User
        </Button>
        <UserStatusBadge status={user.status ?? 'active'} />
        <UserOnboardingBadge onboarding={user.onboarding} />
      </div>

      <div className="grid gap-6 md:grid-cols-2">
        <Card>
          <CardHeader>
            <CardTitle>User Information</CardTitle>
            <CardDescription>Basic user details</CardDescription>
          </CardHeader>
          <CardContent className="space-y-4">
            <div className="grid grid-cols-2 gap-4">
              <div>
                <p className="text-sm text-muted-foreground">First Name</p>
                <p className="font-medium">{user.first_name}</p>
              </div>
              <div>
                <p className="text-sm text-muted-foreground">Last Name</p>
                <p className="font-medium">{user.last_name}</p>
              </div>
              <div>
                <p className="text-sm text-muted-foreground">Email</p>
                <p className="font-medium">{user.email}</p>
              </div>
              <div>
                <p className="text-sm text-muted-foreground">Company</p>
                <p className="font-medium">{user.company_name || '-'}</p>
              </div>
              <div>
                <p className="text-sm text-muted-foreground">Role</p>
                <Select
                  value={user.role ?? 'member'}
                  onValueChange={(value) => {
                    if (!id) return;
                    roleMutation.mutate({
                      path: { user_id: id },
                      body: { role: value as UserRole },
                    });
                  }}
                  disabled={roleMutation.isPending}
                >
                  <SelectTrigger className="w-full">
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value="member">Member</SelectItem>
                    <SelectItem value="approver">Approver</SelectItem>
                    <SelectItem value="admin">Admin</SelectItem>
                  </SelectContent>
                </Select>
              </div>
              <div>
                <p className="text-sm text-muted-foreground">Administrator</p>
                <div className="flex items-center gap-2 mt-1">
                  <Switch
                    id="is-admin"
                    checked={user.is_administrator ?? false}
                    onCheckedChange={(checked) => {
                      if (!id) return;
                      adminUpdateMutation.mutate({
                        path: { user_id: id },
                        body: { is_administrator: checked },
                      });
                    }}
                    disabled={isViewingSelf || adminUpdateMutation.isPending}
                  />
                  <Label htmlFor="is-admin" className="text-sm">
                    {user.is_administrator ? 'Yes' : 'No'}
                  </Label>
                  {isViewingSelf && (
                    <span className="text-xs text-muted-foreground">(cannot modify own status)</span>
                  )}
                </div>
              </div>
            </div>
          </CardContent>
        </Card>

        <Card>
          <CardHeader>
            <CardTitle>Status Actions</CardTitle>
            <CardDescription>Manage user account status</CardDescription>
          </CardHeader>
          <CardContent className="space-y-4">
            <div className="flex flex-wrap gap-2">
              {user.status !== 'active' && (
                <Button
                  variant="outline"
                  onClick={() => handleStatusChange('active')}
                  disabled={statusMutation.isPending}
                >
                  <UserCheck className="h-4 w-4 mr-2" />
                  Activate
                </Button>
              )}
              {user.status === 'active' && (
                <Button
                  variant="outline"
                  onClick={() => handleStatusChange('suspended')}
                  disabled={statusMutation.isPending}
                >
                  <UserX className="h-4 w-4 mr-2" />
                  Suspend
                </Button>
              )}
              {user.status !== 'deleted' && (
                <Button
                  variant="destructive"
                  onClick={() => handleStatusChange('deleted')}
                  disabled={statusMutation.isPending}
                >
                  <Trash2 className="h-4 w-4 mr-2" />
                  Delete
                </Button>
              )}
            </div>
          </CardContent>
        </Card>
      </div>

      {user.scim_attributes && Object.keys(user.scim_attributes).length > 0 && (
        <Card>
          <CardHeader>
            <CardTitle>IdP Attributes</CardTitle>
            <CardDescription>Extra attributes provisioned via SCIM</CardDescription>
          </CardHeader>
          <CardContent>
            <div className="grid grid-cols-2 md:grid-cols-3 gap-4">
              {Array.isArray(user.scim_attributes.phoneNumbers) && (
                <div>
                  <p className="text-sm text-muted-foreground">Phone</p>
                  <p className="font-medium">
                    {(user.scim_attributes.phoneNumbers as Array<{ value: string; type?: string }>)
                      .map((p) => p.value)
                      .join(', ')}
                  </p>
                </div>
              )}
              {Object.entries(user.scim_attributes)
                .filter(([key]) => key.startsWith('urn:'))
                .flatMap(([, ext]) =>
                  Object.entries(ext as Record<string, unknown>)
                )
                .map(([key, value]) => (
                  <div key={key}>
                    <p className="text-sm text-muted-foreground">{key}</p>
                    <p className="font-medium">{String(value)}</p>
                  </div>
                ))}
              {Object.entries(user.scim_attributes)
                .filter(([key]) => key !== 'phoneNumbers' && !key.startsWith('urn:'))
                .map(([key, value]) => (
                  <div key={key}>
                    <p className="text-sm text-muted-foreground">{key}</p>
                    <p className="font-medium">
                      {typeof value === 'object' ? JSON.stringify(value) : String(value)}
                    </p>
                  </div>
                ))}
            </div>
          </CardContent>
        </Card>
      )}

      {user.onboarding && <OnboardingIssuesCard onboarding={user.onboarding} />}

      <Card>
        <CardHeader>
          <CardTitle>Group Memberships</CardTitle>
          <CardDescription>Manage user's group memberships and roles</CardDescription>
        </CardHeader>
        <CardContent className="space-y-4">
          {/* Add to Group */}
          <div className="flex items-center gap-2 p-3 border rounded-lg bg-card">
            <div className="text-sm text-muted-foreground min-w-[80px]">Add to:</div>
            <SearchableSelect
              className="w-[200px]"
              value={selectedGroupToAdd}
              onChange={setSelectedGroupToAdd}
              onSearchChange={setGroupSearch}
              isLoading={groupsLoading}
              total={groupsTotal}
              placeholder="Select group"
              searchPlaceholder="Search groups..."
              emptyLabel={groupSearch ? 'No groups match your search' : 'No available groups'}
              options={availableGroups.map((group) => ({
                value: group.id.toString(),
                label: group.name,
                hint: group.description ?? undefined,
              }))}
            />
            <div className="text-sm text-muted-foreground">with role:</div>
            <Select value={selectedRole} onValueChange={(val) => setSelectedRole(val as GroupRole)}>
              <SelectTrigger className="w-[130px]">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value="read">Read</SelectItem>
                <SelectItem value="write">Write</SelectItem>
                <SelectItem value="manager">Manager</SelectItem>
              </SelectContent>
            </Select>
            <Button
              onClick={handleAddGroup}
              disabled={!selectedGroupToAdd || groupsMutation.isPending}
              size="sm"
            >
              <Plus className="h-4 w-4 mr-1" />
              Add
            </Button>
          </div>

          {/* Current Memberships */}
          {user.groups?.length === 0 ? (
            <div className="text-center py-12 text-sm text-muted-foreground">
              No group memberships yet
            </div>
          ) : (
            <div className="rounded-lg border">
              <Table>
                <TableHeader>
                  <TableRow>
                    <TableHead>Group</TableHead>
                    <TableHead className="w-[180px]">Role</TableHead>
                    <TableHead className="w-[80px]"></TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {user.groups?.map((group) => (
                    <TableRow key={group.group_id}>
                      <TableCell className="font-medium">{group.group_name}</TableCell>
                      <TableCell>
                        <Popover
                          open={editingRoleGroupId === group.group_id}
                          onOpenChange={(open) => {
                            setEditingRoleGroupId(open ? group.group_id : null);
                          }}
                        >
                          <PopoverTrigger asChild>
                            <Button
                              variant="outline"
                              size="sm"
                              className="h-7 px-3 capitalize"
                              disabled={groupsMutation.isPending || groupRoleMutation.isPending}
                            >
                              {group.group_role}
                            </Button>
                          </PopoverTrigger>
                          <PopoverContent className="w-[160px] p-2" align="start">
                            <div className="space-y-1">
                              {(['read', 'write', 'manager'] as GroupRole[]).map((role) => (
                                <Button
                                  key={role}
                                  variant={group.group_role === role ? 'secondary' : 'ghost'}
                                  size="sm"
                                  className="w-full justify-start capitalize"
                                  onClick={() => {
                                    if (role !== group.group_role) {
                                      handleUpdateGroupRole(group.group_id, role);
                                    }
                                    setEditingRoleGroupId(null);
                                  }}
                                >
                                  {role}
                                </Button>
                              ))}
                            </div>
                          </PopoverContent>
                        </Popover>
                      </TableCell>
                      <TableCell className="text-right">
                        <Button
                          size="icon"
                          variant="ghost"
                          className="h-8 w-8 hover:text-destructive"
                          onClick={() => handleRemoveGroup(group.group_id)}
                          disabled={groupsMutation.isPending || groupRoleMutation.isPending}
                        >
                          <X className="h-4 w-4" />
                        </Button>
                      </TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            </div>
          )}
        </CardContent>
      </Card>

      <UserEffectiveAccessCard userId={user.id} firstName={user.first_name} groups={user.groups ?? []} />

      {confirmDialog && (
        <ConfirmDialog
          open={confirmDialog.open}
          onOpenChange={(open) => !open && setConfirmDialog(null)}
          title={confirmDialog.title}
          description={confirmDialog.description}
          confirmLabel={confirmDialog.status === 'deleted' ? 'Delete' : 'Confirm'}
          variant={confirmDialog.status === 'deleted' ? 'destructive' : 'default'}
          onConfirm={executeStatusChange}
          isLoading={statusMutation.isPending}
        />
      )}
    </div>
  );
}
