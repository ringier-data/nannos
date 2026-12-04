import { useState } from 'react';
import { Plus, ShieldOff } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Checkbox } from '@/components/ui/checkbox';
import { Label } from '@/components/ui/label';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { GroupGrantPicker } from '@/components/GroupGrantPicker';
import type { GrantTarget } from '@/hooks/use-group-grants';
import { ToolGrantEditor, type GrantRow } from './ToolGrantEditor';
import { toolsLabel } from './access';
import { ToolPickerDialog } from './ToolPickerDialog';
import type { ChecklistTool } from './ToolChecklist';
import type { GrantDrafts } from './grants';

function members(count: number | undefined): string | undefined {
  return count === undefined ? undefined : `${count} member${count === 1 ? '' : 's'}`;
}

/**
 * Who may use one server, as an editable list of groups (all of them, unpaged) with "Grant
 * to groups" — a server-searched, paged picker whose selection is kept while searching. The
 * same table and tool picker the group page uses. Works on drafts: the owner saves them
 * (a dialog's Save, the Add wizard's create) or writes each change at once.
 */
export function ServerAccessEditor({
  value,
  onChange,
  serverName,
  serverLabel,
  knownTools,
  totalTools,
  disabled = false,
}: {
  value: GrantDrafts;
  onChange: (next: GrantDrafts) => void;
  /** The registered server, whose tools the picker lists (absent while adding one). */
  serverName?: string;
  serverLabel: string;
  /** What Check server listed, for a server not registered yet. */
  knownTools?: ChecklistTool[] | null;
  totalTools?: number | null;
  disabled?: boolean;
}) {
  const [granting, setGranting] = useState(false);
  const [picking, setPicking] = useState<{ ids: number[]; initial: string[]; forWhom: string } | null>(null);

  const rows: GrantRow[] = Object.entries(value)
    .map(([id, g]) => ({ key: id, title: g.name, subtitle: members(g.memberCount), tools: g.tools }))
    .sort((a, b) => a.title.localeCompare(b.title));

  const update = (ids: number[], tools: string[] | null | 'remove') => {
    const next = { ...value };
    for (const id of ids) {
      if (tools === 'remove') delete next[id];
      else if (next[id]) next[id] = { ...next[id], tools };
    }
    onChange(next);
  };
  const choose = (keys: string[]) => {
    const ids = keys.map(Number);
    const first = value[ids[0]];
    setPicking({
      ids,
      initial: ids.length === 1 && first?.tools ? first.tools : [],
      forWhom: ids.length === 1 ? (first?.name ?? 'the group') : `${ids.length} groups`,
    });
  };

  return (
    <div className="space-y-3" data-testid="server-access">
      <div className="flex items-start justify-between gap-2">
        <p className="text-xs text-muted-foreground">
          Members of these groups can use {serverLabel}'s tools. A user gets the union of their groups. Being an
          administrator doesn't grant tools.
        </p>
        <Button type="button" size="sm" variant="outline" onClick={() => setGranting(true)} disabled={disabled}>
          <Plus className="h-4 w-4 mr-1" />
          Grant to groups
        </Button>
      </div>
      <ToolGrantEditor
        rows={rows}
        rowNoun="Group"
        totalTools={totalTools}
        disabled={disabled}
        onSetAll={(keys) => update(keys.map(Number), null)}
        onChoose={choose}
        onRemove={(keys) => update(keys.map(Number), 'remove')}
        empty={
          <div className="flex flex-col items-center gap-2 rounded-md border border-dashed p-6 text-center">
            <ShieldOff className="h-6 w-6 text-amber-600" />
            <div className="font-medium">Nobody can use this server yet</div>
            <p className="max-w-md text-xs text-muted-foreground">
              Its tools appear only for members of groups you grant it to. Being an administrator doesn't grant tools.
            </p>
            <Button type="button" size="sm" onClick={() => setGranting(true)} disabled={disabled}>
              Grant to groups
            </Button>
          </div>
        }
      />

      <GrantToGroupsDialog
        open={granting}
        serverName={serverName}
        serverLabel={serverLabel}
        knownTools={knownTools}
        granted={value}
        onCancel={() => setGranting(false)}
        onGrant={(groups, tools) => {
          const next = { ...value };
          for (const g of groups) next[g.id] = { name: g.name, memberCount: g.memberCount, tools };
          onChange(next);
          setGranting(false);
        }}
      />

      <ToolPickerDialog
        open={!!picking}
        serverName={serverName}
        serverLabel={serverLabel}
        forWhom={picking?.forWhom ?? ''}
        initial={picking?.initial ?? []}
        knownTools={knownTools}
        onCancel={() => setPicking(null)}
        onSave={(tools) => {
          if (picking) update(picking.ids, tools);
          setPicking(null);
        }}
      />
    </div>
  );
}

/** "Grant {server} to groups": pick several groups (kept across search and pages) and one
 *  tools choice for all of them; each can be adjusted afterwards in the table. */
function GrantToGroupsDialog({
  open,
  serverName,
  serverLabel,
  knownTools,
  granted,
  onCancel,
  onGrant,
}: {
  open: boolean;
  serverName?: string;
  serverLabel: string;
  knownTools?: ChecklistTool[] | null;
  granted: GrantDrafts;
  onCancel: () => void;
  onGrant: (groups: GrantTarget[], tools: string[] | null) => void;
}) {
  const [picked, setPicked] = useState<Map<number, GrantTarget>>(new Map());
  const [tools, setTools] = useState<string[] | null>(null);
  const [picking, setPicking] = useState(false);

  const reset = () => {
    setPicked(new Map());
    setTools(null);
  };

  return (
    <Dialog
      open={open}
      onOpenChange={(o) => {
        if (!o) {
          reset();
          onCancel();
        }
      }}
    >
      <DialogContent className="sm:max-w-2xl max-h-[90vh] overflow-y-auto">
        <DialogHeader>
          <DialogTitle>Grant {serverLabel} to groups</DialogTitle>
          <DialogDescription>Choose the groups whose members should use it.</DialogDescription>
        </DialogHeader>
        <div className="space-y-1" role="radiogroup" aria-label="Tools for the groups you add">
          <Label className="text-sm">Tools for the groups you add</Label>
          <div className="flex flex-wrap gap-2">
            <Button
              type="button"
              size="sm"
              role="radio"
              aria-checked={tools === null}
              variant={tools === null ? 'default' : 'outline'}
              onClick={() => setTools(null)}
            >
              All tools (including ones added later)
            </Button>
            <Button
              type="button"
              size="sm"
              role="radio"
              aria-checked={tools !== null}
              variant={tools !== null ? 'default' : 'outline'}
              onClick={() => setPicking(true)}
            >
              {tools === null ? 'Choose tools…' : `${toolsLabel(tools)} — change`}
            </Button>
          </div>
        </div>
        <GroupGrantPicker
          scope="all"
          roleOf={() => undefined}
          onGrant={() => {}}
          emptyMessage="No groups yet. Create one on the Groups page."
          accessHeader="Add"
          renderAccess={(group) => {
            const has = granted[group.id];
            if (has) {
              return <span className="text-xs text-muted-foreground">Has access ({toolsLabel(has.tools)})</span>;
            }
            return (
              <Checkbox
                checked={picked.has(group.id)}
                aria-label={`Add ${group.name}`}
                onCheckedChange={() =>
                  setPicked((prev) => {
                    const next = new Map(prev);
                    if (next.has(group.id)) next.delete(group.id);
                    else next.set(group.id, group);
                    return next;
                  })
                }
              />
            );
          }}
        />
        <DialogFooter className="items-center">
          <span className="mr-auto text-xs text-muted-foreground">
            {picked.size} selected (kept while you search)
          </span>
          <Button
            variant="outline"
            onClick={() => {
              reset();
              onCancel();
            }}
          >
            Cancel
          </Button>
          <Button
            disabled={picked.size === 0 || (tools !== null && tools.length === 0)}
            onClick={() => {
              onGrant(Array.from(picked.values()), tools);
              reset();
            }}
          >
            Grant to {picked.size} group{picked.size === 1 ? '' : 's'}
          </Button>
        </DialogFooter>
        <ToolPickerDialog
          open={picking}
          serverName={serverName}
          serverLabel={serverLabel}
          forWhom="the groups you add"
          initial={tools ?? []}
          knownTools={knownTools}
          onCancel={() => setPicking(false)}
          onSave={(chosen) => {
            setTools(chosen);
            setPicking(false);
          }}
        />
      </DialogContent>
    </Dialog>
  );
}
