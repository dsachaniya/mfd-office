"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Pencil, Plus, Trash2 } from "lucide-react";
import { useState } from "react";
import { useConfirm } from "@/components/confirm";
import { Badge, Button, Card, Empty, ErrorNote, Field, Input, Loading, Modal, PageHeader } from "@/components/ui";
import { api } from "@/lib/api";
import { PartnerOnly, useIsPartner } from "../shared";

type Right = "view" | "edit" | "delete" | "export";
type Perms = Record<string, Right[]>;
type Role = { id: number; name: string; description: string | null; perms: Perms; people: number };
type Catalogue = {
  menus: { key: string; label: string }[];
  rights: { key: Right; label: string }[];
  presets: { role: string; name: string; description: string; perms: Perms }[];
  roles: Role[];
};

const PATH = "/hierarchy/roles";
const blank = { name: "", description: "", perms: {} as Perms };

/** "Clients: view, edit · Reports: view" — the rights a role has, in one line. */
function summary(perms: Perms, cat: Catalogue): string {
  const parts = cat.menus.filter((m) => perms[m.key]?.length).map((m) => `${m.label}: ${perms[m.key].join(", ")}`);
  return parts.length ? parts.join(" · ") : "No access to any menu";
}

function RightsGrid({ cat, perms, onChange }: { cat: Catalogue; perms: Perms; onChange?: (p: Perms) => void }) {
  const has = (menu: string, right: Right) => perms[menu]?.includes(right) ?? false;
  const toggle = (menu: string, right: Right) => {
    if (!onChange) return;
    const now = new Set(perms[menu] ?? []);
    if (now.has(right)) {
      now.delete(right);
      if (right === "view") now.clear(); // nothing else works without view
    } else {
      now.add(right);
      now.add("view");
    }
    onChange({ ...perms, [menu]: cat.rights.map((r) => r.key).filter((r) => now.has(r)) });
  };
  const column = (right: Right) => {
    if (!onChange) return;
    const all = cat.menus.every((m) => has(m.key, right));
    const next: Perms = {};
    for (const m of cat.menus) {
      const now = new Set(perms[m.key] ?? []);
      if (all) {
        now.delete(right);
        if (right === "view") now.clear();
      } else {
        now.add(right);
        now.add("view");
      }
      next[m.key] = cat.rights.map((r) => r.key).filter((r) => now.has(r));
    }
    onChange(next);
  };
  return (
    <div className="overflow-x-auto">
      <table className="w-full text-sm">
        <thead>
          <tr className="text-left text-xs text-muted">
            <th className="py-2 pr-3 font-medium">Menu</th>
            {cat.rights.map((r) => (
              <th key={r.key} className="px-2 py-2 text-center font-medium">
                {onChange ? (
                  <button type="button" className="hover:text-ink hover:underline" onClick={() => column(r.key)} title={`Tick or clear ${r.label} for every menu`}>
                    {r.label}
                  </button>
                ) : (
                  r.label
                )}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {cat.menus.map((m) => (
            <tr key={m.key} className="border-t border-line">
              <td className="py-2 pr-3">{m.label}</td>
              {cat.rights.map((r) => (
                <td key={r.key} className="px-2 py-2 text-center">
                  <input
                    type="checkbox"
                    aria-label={`${r.label} in ${m.label}`}
                    checked={has(m.key, r.key)}
                    disabled={!onChange}
                    onChange={() => toggle(m.key, r.key)}
                    className="size-4 cursor-pointer accent-brand disabled:cursor-default"
                  />
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

export default function RolesPage() {
  const partner = useIsPartner();
  const client = useQueryClient();
  const { confirm, dialog } = useConfirm();
  const [editing, setEditing] = useState<number | "new" | null>(null);
  const [form, setForm] = useState(blank);
  const [viewing, setViewing] = useState<string | null>(null);
  const { data, error, isLoading } = useQuery({ queryKey: ["hierarchy", "roles"], queryFn: () => api.get<Catalogue>(PATH) });
  const refresh = () => client.invalidateQueries({ queryKey: ["hierarchy"] });

  const save = useMutation({
    meta: { toast: "Role saved" },
    mutationFn: () => (editing === "new" ? api.post<Role>(PATH, form) : api.patch<Role>(`${PATH}/${editing}`, form)),
    onSuccess: () => {
      refresh();
      setEditing(null);
    },
  });
  const remove = useMutation({ meta: { toast: "Role deleted" }, mutationFn: (id: number) => api.del(`${PATH}/${id}`), onSuccess: refresh });

  if (isLoading) return <Loading />;
  if (error || !data) return <ErrorNote error={error ?? "No data"} />;

  function open(role: Role | null) {
    save.reset();
    setForm(role ? { name: role.name, description: role.description ?? "", perms: role.perms } : blank);
    setEditing(role ? role.id : "new");
  }
  async function ask(role: Role) {
    const yes = await confirm({
      title: `Delete ${role.name}?`,
      message:
        role.people > 0
          ? `${role.people} ${role.people === 1 ? "person uses" : "people use"} this role. They go back to the default rights of their login type (staff, relationship manager or sub-broker).`
          : "Nobody uses this role.",
      confirmLabel: "Delete",
      danger: true,
    });
    if (yes) remove.mutate(role.id);
  }
  const preset = data.presets.find((p) => p.role === viewing);

  return (
    <>
      <PageHeader title="Roles and permissions" hint="What each login can see and do, menu by menu. Partners always have every right.">
        {partner && (
          <Button variant="primary" onClick={() => open(null)}>
            <Plus size={16} /> New role
          </Button>
        )}
      </PageHeader>
      {!partner && <PartnerOnly />}
      <ErrorNote error={remove.error} />

      <div className="space-y-4">
        <Card title="Custom roles">
          {data.roles.length === 0 ? (
            <Empty>No custom roles yet. Make one, then give it to people on the Team hierarchy page.</Empty>
          ) : (
            <ul className="divide-y divide-line">
              {data.roles.map((r) => (
                <li key={r.id} className="flex flex-col gap-2 py-3 lg:flex-row lg:items-start lg:justify-between">
                  <div className="min-w-0">
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="font-medium">{r.name}</span>
                      <Badge tone="grey">{`${r.people} ${r.people === 1 ? "person" : "people"}`}</Badge>
                      {!Object.values(r.perms).some((v) => v.includes("export")) && <Badge tone="amber">No export</Badge>}
                    </div>
                    {r.description && <p className="text-sm text-muted">{r.description}</p>}
                    <p className="mt-1 text-xs text-muted">{summary(r.perms, data)}</p>
                  </div>
                  {partner && (
                    <span className="flex shrink-0 gap-1.5">
                      <Button small onClick={() => open(r)} aria-label={`Edit ${r.name}`}>
                        <Pencil size={13} /> Edit
                      </Button>
                      <Button small variant="danger" onClick={() => ask(r)} aria-label={`Delete ${r.name}`} disabled={remove.isPending}>
                        <Trash2 size={13} />
                      </Button>
                    </span>
                  )}
                </li>
              ))}
            </ul>
          )}
        </Card>

        <Card title="Built in">
          <p className="mb-3 text-sm text-muted">The rights a login has when no custom role is chosen for it.</p>
          <ul className="divide-y divide-line">
            <li className="py-3">
              <div className="font-medium">Partner</div>
              <p className="text-sm text-muted">Every right in every menu, the whole firm, and the only login that can change settings, roles and the hierarchy.</p>
            </li>
            {data.presets.map((p) => (
              <li key={p.role} className="flex flex-col gap-2 py-3 lg:flex-row lg:items-start lg:justify-between">
                <div className="min-w-0">
                  <div className="font-medium">{p.name}</div>
                  <p className="text-sm text-muted">{p.description}</p>
                </div>
                <Button small onClick={() => setViewing(p.role)}>See rights</Button>
              </li>
            ))}
          </ul>
        </Card>
      </div>

      <p className="mt-3 text-xs text-muted">
        View opens a menu; Add and edit saves changes in it; Delete removes records; Export downloads files (CSV, Excel). Rights are checked on the server for every
        request, so a hidden button is never the only guard. Changing the firm&apos;s own set-up inside a menu (risk questionnaire, model portfolios, message
        templates, alert settings) also needs Add and edit in Settings. Who sees which clients is set separately, per person, on the Team hierarchy page; someone
        who sees only part of the firm cannot send campaigns.
      </p>

      <Modal title={editing === "new" ? "New role" : "Edit role"} open={editing !== null} onClose={() => setEditing(null)} wide>
        <form
          className="space-y-3"
          onSubmit={(e) => {
            e.preventDefault();
            save.mutate();
          }}
        >
          <ErrorNote error={save.error} />
          <div className="grid gap-3 sm:grid-cols-2">
            <Field label="Name">
              <Input value={form.name} onChange={(e) => setForm((f) => ({ ...f, name: e.target.value }))} required maxLength={80} placeholder="Back office" />
            </Field>
            <Field label="Description" hint="Optional.">
              <Input value={form.description} onChange={(e) => setForm((f) => ({ ...f, description: e.target.value }))} maxLength={200} />
            </Field>
          </div>
          <RightsGrid cat={data} perms={form.perms} onChange={(perms) => setForm((f) => ({ ...f, perms }))} />
          <p className="text-xs text-muted">Ticking any right also ticks View. Click a column name to tick or clear it for every menu.</p>
          <div className="flex justify-end gap-2">
            <Button type="button" onClick={() => setEditing(null)}>Cancel</Button>
            <Button variant="primary" type="submit" disabled={save.isPending}>{save.isPending ? "Saving" : "Save role"}</Button>
          </div>
        </form>
      </Modal>

      <Modal title={preset ? preset.name : "Rights"} open={!!preset} onClose={() => setViewing(null)} wide>
        {preset && <RightsGrid cat={data} perms={preset.perms} />}
      </Modal>
      {dialog}
    </>
  );
}
