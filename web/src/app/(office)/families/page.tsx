"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Crown, Pencil, Plus, Trash2, UserMinus } from "lucide-react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect, useState } from "react";
import { useConfirm } from "@/components/confirm";
import { type Column, DataTable } from "@/components/data-table";
import { Badge, Button, ErrorNote, Field, Input, Loading, Modal, PageHeader, Select, Stat, StatGrid } from "@/components/ui";
import { api } from "@/lib/api";
import { inr, inrShort } from "@/lib/format";
import { ClientChecklist, type FamilyRow, useFamilies } from "../clients/shared";

type Person = { id: number; name: string; pan: string | null; city: string | null; is_family_head: boolean; aum: number | null; has_login: boolean };
type Detail = FamilyRow & { people: Person[] };

const columns: Column<FamilyRow>[] = [
  { key: "name", label: "Family", render: (f) => <span className="font-medium">{f.name}</span> },
  { key: "head", label: "Head", render: (f) => f.head?.name ?? <span className="text-amber-700 dark:text-amber-300">No head</span>, value: (f) => f.head?.name ?? "" },
  { key: "members", label: "Members", align: "right", total: true, format: (n) => String(n) },
  { key: "aum", label: "AUM", align: "right", render: (f) => inr(f.aum), total: true, format: inr },
];

export default function FamiliesPage() {
  const router = useRouter();
  const { data: rows, error, isLoading } = useFamilies(true);
  const [creating, setCreating] = useState(false);
  // "/families?id=7" (from a client's page) opens that family straight away
  const [open, setOpen] = useState<number | null>(() => {
    if (typeof window === "undefined") return null;
    const id = Number(new URLSearchParams(window.location.search).get("id"));
    return Number.isFinite(id) && id > 0 ? id : null;
  });
  useEffect(() => {
    if (window.location.search.includes("id=")) router.replace("/families");
  }, [router]);

  if (isLoading) return <Loading />;
  if (error || !rows) return <ErrorNote error={error ?? "No data"} />;
  const members = rows.reduce((a, f) => a + f.members, 0);

  return (
    <>
      <PageHeader title="Families" hint="Group a household's clients so you can see and report on them together. A family head's investor login shows the whole family.">
        <Button variant="primary" onClick={() => setCreating(true)}><Plus size={16} /> New family</Button>
      </PageHeader>
      <StatGrid>
        <Stat label="Families" value={rows.length} />
        <Stat label="Clients in a family" value={members} />
        <Stat label="Family AUM" value={inrShort(rows.reduce((a, f) => a + (f.aum ?? 0), 0))} />
        <Stat label="Without a head" value={rows.filter((f) => !f.head && f.members).length} />
      </StatGrid>
      <DataTable rows={rows} columns={columns} rowKey={(f) => f.id} searchable exportName="families" initialSort={{ key: "aum", desc: true }}
        onRowClick={(f) => setOpen(f.id)} empty="No family yet. Start one to group a household." />
      {creating && <NewFamily onClose={() => setCreating(false)} onMade={(id) => setOpen(id)} />}
      {open !== null && <FamilyPanel id={open} onClose={() => setOpen(null)} />}
    </>
  );
}

function NewFamily({ onClose, onMade }: { onClose: () => void; onMade: (id: number) => void }) {
  const queryClient = useQueryClient();
  const [name, setName] = useState("");
  const [ids, setIds] = useState<number[]>([]);
  const [head, setHead] = useState<string>("");
  const [names, setNames] = useState<Record<number, string>>({});
  const save = useMutation({
    meta: { toast: "Family started" },
    mutationFn: () => api.post<Detail>("/families", { name: name.trim(), member_ids: ids, head_id: head ? Number(head) : ids[0] ?? null }),
    onSuccess: (f) => {
      queryClient.invalidateQueries({ queryKey: ["families"] });
      queryClient.invalidateQueries({ queryKey: ["clients"] });
      onClose();
      onMade(f.id);
    },
  });
  return (
    <Modal title="New family" open onClose={onClose} wide>
      <form className="space-y-3" onSubmit={(e) => { e.preventDefault(); save.mutate(); }}>
        <ErrorNote error={save.error} />
        <Field label="Family name"><Input required minLength={2} maxLength={160} value={name} onChange={(e) => setName(e.target.value)} placeholder="Mehta family" /></Field>
        <Field label="Members" hint="Anyone already in another family moves out of it."><ClientChecklist value={ids} onChange={(v, n) => { setIds(v); setNames(n); if (head && !v.includes(Number(head))) setHead(""); }} /></Field>
        {ids.length > 0 && (
          <Field label="Head of the family" hint="Their investor login will show every member's holdings.">
            <Select value={head || String(ids[0])} onChange={(e) => setHead(e.target.value)} options={ids.map((i) => ({ value: i, label: names[i] ?? `Client ${i}` }))} />
          </Field>
        )}
        <div className="flex justify-end gap-2">
          <Button type="button" onClick={onClose}>Cancel</Button>
          <Button variant="primary" disabled={save.isPending}>{save.isPending ? "Saving…" : "Start family"}</Button>
        </div>
      </form>
    </Modal>
  );
}

function FamilyPanel({ id, onClose }: { id: number; onClose: () => void }) {
  const queryClient = useQueryClient();
  const { confirm, dialog } = useConfirm();
  const [renaming, setRenaming] = useState(false);
  const [adding, setAdding] = useState(false);
  const { data: fam, error, isLoading } = useQuery({ queryKey: ["families", "one", id], queryFn: () => api.get<Detail>(`/families/${id}`) });
  const refresh = () => {
    queryClient.invalidateQueries({ queryKey: ["families"] });
    queryClient.invalidateQueries({ queryKey: ["clients"] });
    queryClient.invalidateQueries({ queryKey: ["client"] });
  };
  const head = useMutation({ meta: { toast: "Head changed" }, mutationFn: (p: Person) => api.put(`/families/${id}/head`, { client_id: p.id }), onSuccess: refresh });
  const out = useMutation({ meta: { toast: "Taken out of the family" }, mutationFn: (p: Person) => api.del(`/families/${id}/members/${p.id}`), onSuccess: refresh });
  const remove = useMutation({
    meta: { toast: "Family removed" },
    mutationFn: () => api.del(`/families/${id}`),
    onSuccess: () => {
      refresh();
      onClose();
    },
  });

  return (
    <Modal title={fam?.name ?? "Family"} open onClose={onClose} wide>
      {isLoading ? <Loading /> : error || !fam ? <ErrorNote error={error ?? "Family not found"} /> : (
        <div className="space-y-4">
          <ErrorNote error={head.error ?? out.error ?? remove.error} />
          <div className="flex flex-wrap items-center gap-2 text-sm">
            <span className="text-muted">{fam.members} {fam.members === 1 ? "member" : "members"} · {inrShort(fam.aum)}</span>
            <span className="ml-auto flex flex-wrap gap-2">
              <Button small onClick={() => setRenaming(true)}><Pencil size={14} /> Rename</Button>
              <Button small onClick={() => setAdding(true)}><Plus size={14} /> Add members</Button>
            </span>
          </div>
          <ul className="divide-y divide-line rounded-xl border border-line text-sm">
            {fam.people.map((p) => (
              <li key={p.id} className="flex flex-wrap items-center gap-2 px-3 py-2.5">
                <span className="min-w-0 flex-1">
                  <Link href={`/clients/${p.id}`} className="font-medium hover:text-brand">{p.name}</Link>
                  <span className="block text-xs text-muted">{[p.pan, p.city, p.has_login ? "has an investor login" : null].filter(Boolean).join(" · ") || "–"}</span>
                </span>
                <span className="num shrink-0">{inr(p.aum)}</span>
                {p.is_family_head ? <Badge tone="blue">Head</Badge> : (
                  <Button
                    small
                    variant="ghost"
                    disabled={head.isPending}
                    onClick={async () =>
                      (await confirm({
                        title: `Make ${p.name} the head?`,
                        message: `${fam.head ? `${fam.head.name} stays in the family as a member. ` : ""}${p.has_login ? `${p.name}'s investor login will show the whole family's holdings.` : "If they get an investor login, it will show the whole family's holdings."}`,
                        confirmLabel: "Make head",
                      })) && head.mutate(p)
                    }
                  >
                    <Crown size={14} /> Make head
                  </Button>
                )}
                <Button
                  small
                  variant="ghost"
                  aria-label={`Take ${p.name} out of the family`}
                  disabled={out.isPending}
                  onClick={async () =>
                    (await confirm({
                      title: `Take ${p.name} out of ${fam.name}?`,
                      message: `They stay a client, without a family.${p.is_family_head ? " The family will have no head until you choose one." : ""}`,
                      confirmLabel: "Take out",
                    })) && out.mutate(p)
                  }
                >
                  <UserMinus size={14} />
                </Button>
              </li>
            ))}
            {!fam.people.length && <li className="px-3 py-4 text-center text-muted">No members yet.</li>}
          </ul>
          <div className="flex justify-between gap-2">
            <Button
              variant="danger"
              onClick={async () =>
                (await confirm({
                  title: `Remove the family ${fam.name}?`,
                  message: "Its members stay clients, without a family. No holding or report data is deleted.",
                  confirmLabel: "Remove family",
                  danger: true,
                })) && remove.mutate()
              }
            >
              <Trash2 size={16} /> Remove family
            </Button>
            <Button onClick={onClose}>Close</Button>
          </div>
        </div>
      )}
      {renaming && fam && <Rename fam={fam} onClose={() => setRenaming(false)} onDone={refresh} />}
      {adding && fam && <AddMembers fam={fam} confirm={confirm} onClose={() => setAdding(false)} onDone={refresh} />}
      {dialog}
    </Modal>
  );
}

function Rename({ fam, onClose, onDone }: { fam: Detail; onClose: () => void; onDone: () => void }) {
  const [name, setName] = useState(fam.name);
  const save = useMutation({
    meta: { toast: "Family renamed" },
    mutationFn: () => api.patch(`/families/${fam.id}`, { name: name.trim() }),
    onSuccess: () => {
      onDone();
      onClose();
    },
  });
  return (
    <Modal title="Rename family" open onClose={onClose}>
      <form className="space-y-3" onSubmit={(e) => { e.preventDefault(); save.mutate(); }}>
        <ErrorNote error={save.error} />
        <Field label="Family name"><Input required minLength={2} maxLength={160} value={name} onChange={(e) => setName(e.target.value)} /></Field>
        <div className="flex justify-end gap-2">
          <Button type="button" onClick={onClose}>Cancel</Button>
          <Button variant="primary" disabled={save.isPending}>Save</Button>
        </div>
      </form>
    </Modal>
  );
}

function AddMembers({ fam, confirm, onClose, onDone }: { fam: Detail; confirm: ReturnType<typeof useConfirm>["confirm"]; onClose: () => void; onDone: () => void }) {
  const [ids, setIds] = useState<number[]>([]);
  const save = useMutation({
    meta: { toast: "Members added" },
    mutationFn: () => api.post(`/families/${fam.id}/members`, { client_ids: ids }),
    onSuccess: () => {
      onDone();
      onClose();
    },
  });
  const headLogin = fam.people.find((p) => p.is_family_head)?.has_login;
  const submit = async () => {
    const message = fam.head
      ? `${fam.head.name} leads ${fam.name}.${headLogin ? ` Their investor login will show these clients' holdings too.` : " A head's investor login shows the whole family's holdings."} Anyone in another family moves out of it.`
      : "The first of them becomes the head. Anyone in another family moves out of it.";
    if (await confirm({ title: `Add ${ids.length} to ${fam.name}?`, message, confirmLabel: "Add" })) save.mutate();
  };
  return (
    <Modal title={`Add members to ${fam.name}`} open onClose={onClose}>
      <form className="space-y-3" onSubmit={(e) => { e.preventDefault(); submit(); }}>
        <ErrorNote error={save.error} />
        <ClientChecklist value={ids} onChange={setIds} exclude={fam.people.map((p) => p.id)} />
        <div className="flex justify-end gap-2">
          <Button type="button" onClick={onClose}>Cancel</Button>
          <Button variant="primary" disabled={!ids.length || save.isPending}>Add</Button>
        </div>
      </form>
    </Modal>
  );
}
