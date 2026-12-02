"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import clsx from "clsx";
import { ArrowLeft, Download, FolderInput, Plus, Save, Tag, Trash2, X } from "lucide-react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useState } from "react";
import { useConfirm } from "@/components/confirm";
import { type Column, DataTable } from "@/components/data-table";
import { Badge, Button, Card, Empty, ErrorNote, Field, Input, Loading, Modal, PageHeader, Select, Stat, StatGrid } from "@/components/ui";
import { api } from "@/lib/api";
import { inr, inrShort } from "@/lib/format";
import { isOffice, useArn, useCanExportHere, useHierarchyMe, useMe } from "@/lib/session";
import { TagChips, TagInput, downloadFile, useFamilies, useTags } from "../shared";

type Rule = { field: string; op: string; value: string | number | (string | number)[] };
type Group = { match: "all" | "any"; rules: Item[] };
type Item = Rule | Group;
type FieldSpec = { field: string; label: string; ops: string[]; type: "money" | "number" | "text" | "choice"; choices?: string[] };
type Fields = { fields: FieldSpec[]; ops: Record<string, string>; max_depth: number };
type Saved = { id: number; name: string; rules: Group; description: string; count: number | null };
type Person = {
  id: number; name: string; pan: string | null; email: string | null; mobile: string | null; city: string | null; age: number | null;
  family_id: number | null; family: string | null; is_family_head: boolean; kyc_status: string; aum: number | null; sip_monthly: number | null;
  sip_status: "active" | "paused" | "none"; tags: string[];
};
type Result = { description: string; count: number; aum: number; clients: Person[] };

const isGroup = (i: Item): i is Group => "rules" in i;
const EMPTY: Group = { match: "all", rules: [] };
const DEFAULTS: Record<string, Rule> = {
  aum: { field: "aum", op: "gte", value: 500000 },
  category: { field: "category", op: "holds", value: "Equity" },
  sip: { field: "sip", op: "is", value: "active" },
  city: { field: "city", op: "is", value: "" },
  age: { field: "age", op: "gte", value: 60 },
  tag: { field: "tag", op: "has", value: "" },
};
const SIP_WORDS: Record<string, string> = { active: "has a live SIP", none: "has no live SIP", paused: "has a paused SIP", ceased: "has a stopped SIP" };

/** The rules as the API wants them: numbers as numbers, empty values left for the API to refuse in words. */
function toApi(g: Group): Group {
  return {
    match: g.match,
    rules: g.rules.map((r) => {
      if (isGroup(r)) return toApi(r);
      if (r.op === "between" && Array.isArray(r.value)) return { ...r, value: [Number(r.value[0]), Number(r.value[1])] };
      return r.field === "aum" || r.field === "age" ? { ...r, value: Number(r.value) } : r;
    }),
  };
}

function RuleRow({ rule, fields, ops, tags, onChange, onRemove }: {
  rule: Rule; fields: FieldSpec[]; ops: Record<string, string>; tags: string[]; onChange: (r: Rule) => void; onRemove: () => void;
}) {
  const spec = fields.find((f) => f.field === rule.field) ?? fields[0];
  const numeric = spec.type === "money" || spec.type === "number";
  const pair = Array.isArray(rule.value) ? rule.value : [rule.value, rule.value];
  const text = Array.isArray(rule.value) ? rule.value.join(", ") : String(rule.value);
  return (
    <div className="flex flex-col gap-2 rounded-xl border border-line bg-surface p-2.5 lg:flex-row lg:items-center">
      <Select aria-label="Field" className="w-48" value={rule.field} onChange={(e) => onChange({ ...DEFAULTS[e.target.value] })} options={fields.map((f) => ({ value: f.field, label: f.label }))} />
      <Select
        aria-label="Test"
        className="w-40"
        value={rule.op}
        onChange={(e) => {
          const op = e.target.value;
          const value = op === "between" ? [Number(pair[0]) || 0, Number(pair[1] ?? pair[0]) || 0]
            : rule.op === "between" ? pair[0] : text;
          onChange({ ...rule, op, value });
        }}
        options={spec.ops.map((o) => ({ value: o, label: ops[o] ?? o }))}
      />
      <div className="flex flex-1 items-center gap-2">
        {rule.op === "between" ? (
          <>
            <Input aria-label="From" type="number" inputMode="decimal" value={String(pair[0])} onChange={(e) => onChange({ ...rule, value: [e.target.value, pair[1]] })} />
            <span className="text-sm text-muted">and</span>
            <Input aria-label="To" type="number" inputMode="decimal" value={String(pair[1])} onChange={(e) => onChange({ ...rule, value: [pair[0], e.target.value] })} />
          </>
        ) : spec.type === "choice" ? (
          <Select aria-label="Value" value={String(rule.value)} onChange={(e) => onChange({ ...rule, value: e.target.value })} options={(spec.choices ?? []).map((c) => ({ value: c, label: SIP_WORDS[c] ?? c }))} />
        ) : numeric ? (
          <Input aria-label="Value" type="number" inputMode="decimal" value={String(rule.value)} onChange={(e) => onChange({ ...rule, value: e.target.value })} />
        ) : (
          <>
            <Input
              aria-label="Value"
              list={`choices-${rule.field}`}
              maxLength={rule.op === "in" ? 400 : 80}
              placeholder={rule.op === "in" ? "Surat, Pune, Vadodara" : rule.field === "category" ? "Equity, Debt, Hybrid or a fund category" : ""}
              value={text}
              onChange={(e) => onChange({ ...rule, value: e.target.value })}
            />
            <datalist id={`choices-${rule.field}`}>
              {(rule.field === "tag" ? tags : spec.choices ?? []).map((c) => <option key={c} value={c} />)}
            </datalist>
          </>
        )}
        {spec.type === "money" && rule.op !== "between" && <span className="hidden shrink-0 text-xs text-muted lg:inline">{inrShort(Number(rule.value) || 0)}</span>}
        <Button type="button" small variant="ghost" aria-label="Remove rule" onClick={onRemove}><X size={14} /></Button>
      </div>
    </div>
  );
}

function GroupEditor({ group, onChange, fields, ops, tags, depth, onRemove }: {
  group: Group; onChange: (g: Group) => void; fields: FieldSpec[]; ops: Record<string, string>; tags: string[]; depth: number; onRemove?: () => void;
}) {
  const setItem = (i: number, item: Item) => onChange({ ...group, rules: group.rules.map((r, j) => (j === i ? item : r)) });
  const drop = (i: number) => onChange({ ...group, rules: group.rules.filter((_, j) => j !== i) });
  return (
    <div className={clsx("space-y-2", depth > 1 && "rounded-2xl border border-dashed border-brand/40 bg-brand/5 p-3")}>
      <div className="flex flex-wrap items-center gap-2 text-sm">
        <span className="text-muted">{depth > 1 ? "A group where" : "Clients where"}</span>
        <Select aria-label="Match" className="w-28" value={group.match} onChange={(e) => onChange({ ...group, match: e.target.value as Group["match"] })}
          options={[{ value: "all", label: "all (AND)" }, { value: "any", label: "any (OR)" }]} />
        <span className="text-muted">of these are true</span>
        {onRemove && <Button type="button" small variant="ghost" className="ml-auto" onClick={onRemove}><Trash2 size={14} /> Remove group</Button>}
      </div>
      {group.rules.map((item, i) =>
        isGroup(item) ? (
          <GroupEditor key={i} group={item} depth={depth + 1} fields={fields} ops={ops} tags={tags} onChange={(g) => setItem(i, g)} onRemove={() => drop(i)} />
        ) : (
          <RuleRow key={i} rule={item} fields={fields} ops={ops} tags={tags} onChange={(r) => setItem(i, r)} onRemove={() => drop(i)} />
        ),
      )}
      {!group.rules.length && <p className="text-sm text-muted">No rules yet: every client is in.</p>}
      <div className="flex flex-wrap gap-2">
        <Button type="button" small onClick={() => onChange({ ...group, rules: [...group.rules, { ...DEFAULTS.aum }] })}><Plus size={14} /> Rule</Button>
        {depth < 2 && (
          <Button type="button" small onClick={() => onChange({ ...group, rules: [...group.rules, { match: group.match === "all" ? "any" : "all", rules: [{ ...DEFAULTS.city }, { ...DEFAULTS.tag }] }] })}>
            <Plus size={14} /> Group
          </Button>
        )}
      </div>
    </div>
  );
}

export default function SegmentsPage() {
  const router = useRouter();
  const queryClient = useQueryClient();
  const { arnId } = useArn();
  const { confirm, dialog } = useConfirm();
  const [rules, setRules] = useState<Group>(EMPTY);
  const [applied, setApplied] = useState<Group>(EMPTY);
  const [current, setCurrent] = useState<Saved | null>(null);
  const [picked, setPicked] = useState<number[]>([]);
  const [modal, setModal] = useState<null | "save" | "tag" | "family">(null);
  const [exportError, setExportError] = useState<unknown>(null);
  // segments sit under Clients: running rules needs View, saving, tagging and moving Add and edit
  const { data: me } = useMe();
  const { data: rights } = useHierarchyMe(isOffice(me));
  const may = (right: "edit" | "delete") => !rights?.perms || !!rights.perms.clients?.includes(right);
  const canEdit = may("edit");
  const canDelete = may("delete");
  const canExport = useCanExportHere();

  const fields = useQuery({ queryKey: ["segments", "fields"], queryFn: () => api.get<Fields>("/segments/fields"), staleTime: Infinity });
  const saved = useQuery({ queryKey: ["segments", "saved", arnId], queryFn: () => api.get<Saved[]>("/segments", { arn_id: arnId }) });
  const { data: tagList = [] } = useTags();
  const result = useQuery({
    queryKey: ["segments", "run", JSON.stringify(applied), arnId],
    queryFn: () => api.post<Result>("/segments/run", { rules: toApi(applied) }, { arn_id: arnId }),
    retry: false,
  });

  const show = (g: Group) => {
    setApplied(g);
    setPicked([]);
  };
  const load = (s: Saved) => {
    setCurrent(s);
    setRules(s.rules);
    show(s.rules);
  };
  const remove = useMutation({
    meta: { toast: "Segment deleted" },
    mutationFn: (s: Saved) => api.del(`/segments/${s.id}`),
    onSuccess: (_, s) => {
      queryClient.invalidateQueries({ queryKey: ["segments", "saved"] });
      if (current?.id === s.id) setCurrent(null);
    },
  });
  const update = useMutation({
    meta: { toast: "Segment saved" },
    mutationFn: () => api.patch<Saved>(`/segments/${current!.id}`, { rules: toApi(rules) }),
    onSuccess: (s) => {
      setCurrent(s);
      queryClient.invalidateQueries({ queryKey: ["segments", "saved"] });
    },
  });

  if (fields.isLoading) return <Loading />;
  if (fields.error || !fields.data) return <ErrorNote error={fields.error ?? "Could not load the rule fields"} />;
  const people = result.data?.clients ?? [];
  const changed = JSON.stringify(rules) !== JSON.stringify(applied);
  const savedChanged = current && JSON.stringify(toApi(rules)) !== JSON.stringify(current.rules);
  const chosen = picked;

  const columns: Column<Person>[] = [
    {
      key: "pick", label: "",
      render: (p) => (
        <input
          type="checkbox"
          aria-label={`Choose ${p.name}`}
          className="size-4 accent-brand"
          checked={picked.includes(p.id)}
          onClick={(e) => e.stopPropagation()}
          onChange={() => setPicked((x) => (x.includes(p.id) ? x.filter((i) => i !== p.id) : [...x, p.id]))}
        />
      ),
      value: () => null,
    },
    { key: "name", label: "Client", mobile: "title", render: (p) => <span className="font-medium">{p.name}</span>, value: (p) => p.name },
    { key: "city", label: "City" },
    { key: "age", label: "Age", align: "right" },
    { key: "family", label: "Family", render: (p) => (p.family ? `${p.family}${p.is_family_head ? " (head)" : ""}` : "–"), value: (p) => p.family ?? "" },
    { key: "sip_status", label: "SIP", render: (p) => <Badge tone={p.sip_status === "active" ? "green" : p.sip_status === "paused" ? "amber" : "grey"}>{p.sip_status === "none" ? "no SIP" : p.sip_status}</Badge> },
    { key: "sip_monthly", label: "Monthly SIP", align: "right", render: (p) => inr(p.sip_monthly), total: true, format: inr },
    { key: "tags", label: "Tags", render: (p) => (p.tags.length ? <TagChips tags={p.tags} /> : "–"), value: (p) => p.tags.join("; "), mobile: "hide" },
    { key: "aum", label: "AUM", align: "right", render: (p) => inr(p.aum), total: true, format: inr, mobile: "value" },
  ];

  const shownColumns = canEdit ? columns : columns.filter((c) => c.key !== "pick");

  const exportCsv = async () => {
    setExportError(null);
    try {
      if (current && !savedChanged && !changed) await downloadFile(`/segments/${current.id}/export${arnId ? `?arn_id=${arnId}` : ""}`, `${current.name}.csv`);
      else await downloadFile(`/segments/export${arnId ? `?arn_id=${arnId}` : ""}`, "clients.csv", { rules: toApi(applied) });
    } catch (e) {
      setExportError(e);
    }
  };

  return (
    <>
      <PageHeader title="Segments" hint="Find clients by AUM, what they hold, SIPs, city, age and tags. Save the rules to use them again.">
        <Link href="/clients"><Button><ArrowLeft size={16} /> Clients</Button></Link>
      </PageHeader>

      <Card title="Saved segments" className="mb-4">
        {saved.data?.length ? (
          <div className="flex flex-wrap gap-2">
            {saved.data.map((s) => (
              <span key={s.id} className={clsx("inline-flex items-center rounded-full border text-sm", current?.id === s.id ? "border-brand bg-brand/10" : "border-line bg-surface")}>
                <button type="button" title={s.description} className="py-1.5 pl-3.5 pr-2" onClick={() => load(s)}>
                  {s.name} <span className="num text-muted">{s.count ?? "–"}</span>
                </button>
                {canDelete && <button
                  type="button"
                  aria-label={`Delete ${s.name}`}
                  className="mr-1 rounded-full p-1 text-muted hover:bg-surface-2"
                  onClick={async () => (await confirm({ title: `Delete the segment ${s.name}?`, message: "Only the saved rules go; no client is changed.", confirmLabel: "Delete", danger: true })) && remove.mutate(s)}
                >
                  <X size={13} />
                </button>}
              </span>
            ))}
          </div>
        ) : (
          <p className="text-sm text-muted">None yet. Build rules below and save them.</p>
        )}
        <ErrorNote error={remove.error} />
      </Card>

      <Card title={current ? `Rules: ${current.name}` : "Rules"}>
        <GroupEditor group={rules} onChange={setRules} fields={fields.data.fields} ops={fields.data.ops} tags={tagList.map((t) => t.tag)} depth={1} />
        <div className="mt-4 flex flex-wrap gap-2 border-t border-line pt-4">
          <Button variant="primary" onClick={() => show(rules)} disabled={!changed && !result.error}>Show clients</Button>
          {canEdit && current && savedChanged && <Button disabled={update.isPending} onClick={() => update.mutate()}><Save size={16} /> Save changes</Button>}
          {canEdit && <Button onClick={() => setModal("save")}><Save size={16} /> {current ? "Save as new" : "Save segment"}</Button>}
          {(current || rules.rules.length > 0) && <Button variant="ghost" onClick={() => { setCurrent(null); setRules(EMPTY); show(EMPTY); }}>Start over</Button>}
        </div>
        <ErrorNote error={update.error} />
      </Card>

      <div className="mt-4">
        <ErrorNote error={result.error} />
        {result.isLoading ? <Loading /> : result.data && (
          <>
            <p className="mb-3 text-sm text-muted">{result.data.description}</p>
            <StatGrid>
              <Stat label="Clients" value={result.data.count} />
              <Stat label="AUM through the firm" value={inrShort(result.data.aum)} />
              <Stat label="With a live SIP" value={people.filter((p) => p.sip_status === "active").length} />
              {canEdit && <Stat label="Chosen" value={picked.length} sub={picked.length ? undefined : "Tick clients to tag or move them"} />}
            </StatGrid>
            {people.length ? (
              <DataTable
                rows={people}
                columns={shownColumns}
                rowKey={(p) => p.id}
                searchable
                initialSort={{ key: "aum", desc: true }}
                onRowClick={(p) => router.push(`/clients/${p.id}`)}
                toolbar={
                  <div className="flex flex-wrap gap-2">
                    {canEdit && (
                      <>
                        <Button small onClick={() => setPicked(picked.length === people.length ? [] : people.map((p) => p.id))}>
                          {picked.length === people.length ? "Clear" : `Choose all ${people.length}`}
                        </Button>
                        <Button small disabled={!chosen.length} onClick={() => setModal("tag")}><Tag size={14} /> Tag</Button>
                        <Button small disabled={!chosen.length} onClick={() => setModal("family")}><FolderInput size={14} /> Family</Button>
                      </>
                    )}
                    {canExport && <Button small onClick={exportCsv}><Download size={14} /> CSV</Button>}
                  </div>
                }
              />
            ) : (
              <Empty>No client matches these rules.</Empty>
            )}
            <ErrorNote error={exportError} />
          </>
        )}
      </div>

      {modal === "save" && (
        <SaveSegment rules={toApi(rules)} onClose={() => setModal(null)} onSaved={(s) => { setCurrent(s); setRules(s.rules); show(s.rules); }} />
      )}
      {modal === "tag" && <BulkTag ids={chosen} onClose={() => setModal(null)} onDone={() => queryClient.invalidateQueries({ queryKey: ["segments"] })} />}
      {modal === "family" && (
        <BulkFamily ids={chosen} confirm={confirm} onClose={() => setModal(null)} onDone={() => queryClient.invalidateQueries({ queryKey: ["segments"] })} />
      )}
      {dialog}
    </>
  );
}

function SaveSegment({ rules, onClose, onSaved }: { rules: Group; onClose: () => void; onSaved: (s: Saved) => void }) {
  const queryClient = useQueryClient();
  const [name, setName] = useState("");
  const save = useMutation({
    meta: { toast: "Segment saved" },
    mutationFn: () => api.post<Saved>("/segments", { name: name.trim(), rules }),
    onSuccess: (s) => {
      queryClient.invalidateQueries({ queryKey: ["segments", "saved"] });
      onSaved(s);
      onClose();
    },
  });
  return (
    <Modal title="Save segment" open onClose={onClose}>
      <form className="space-y-3" onSubmit={(e) => { e.preventDefault(); save.mutate(); }}>
        <ErrorNote error={save.error} />
        <Field label="Name" hint="Saved rules are worked out again each time, so new clients who match join in."><Input required minLength={2} maxLength={80} value={name} onChange={(e) => setName(e.target.value)} placeholder="Retired, no SIP" /></Field>
        <div className="flex justify-end gap-2">
          <Button type="button" onClick={onClose}>Cancel</Button>
          <Button variant="primary" disabled={save.isPending}>Save</Button>
        </div>
      </form>
    </Modal>
  );
}

function BulkTag({ ids, onClose, onDone }: { ids: number[]; onClose: () => void; onDone: () => void }) {
  const queryClient = useQueryClient();
  const [add, setAdd] = useState<string[]>([]);
  const [drop, setDrop] = useState<string[]>([]);
  const save = useMutation({
    meta: { toast: "Tags changed" },
    mutationFn: () => api.post<{ added: number; removed: number }>("/clients/bulk/tag", { client_ids: ids, add, remove: drop }),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["clients"] });
      onDone();
      onClose();
    },
  });
  return (
    <Modal title={`Tag ${ids.length} ${ids.length === 1 ? "client" : "clients"}`} open onClose={onClose}>
      <form className="space-y-3" onSubmit={(e) => { e.preventDefault(); save.mutate(); }}>
        <ErrorNote error={save.error} />
        <Field label="Add these tags"><TagInput value={add} onChange={setAdd} /></Field>
        <Field label="Take these tags off"><TagInput value={drop} onChange={setDrop} placeholder="Tag to remove" /></Field>
        <p className="text-xs text-muted">Only your team sees tags.</p>
        <div className="flex justify-end gap-2">
          <Button type="button" onClick={onClose}>Cancel</Button>
          <Button variant="primary" disabled={save.isPending || (!add.length && !drop.length)}>Apply</Button>
        </div>
      </form>
    </Modal>
  );
}

function BulkFamily({ ids, confirm, onClose, onDone }: { ids: number[]; confirm: ReturnType<typeof useConfirm>["confirm"]; onClose: () => void; onDone: () => void }) {
  const queryClient = useQueryClient();
  const { data: families = [] } = useFamilies();
  const [choice, setChoice] = useState("new");
  const [name, setName] = useState("");
  const save = useMutation({
    meta: { toast: "Families changed" },
    mutationFn: () =>
      api.post("/clients/bulk/family", {
        client_ids: ids,
        family_id: choice !== "new" && choice !== "none" ? Number(choice) : null,
        new_family_name: choice === "new" ? name.trim() : null,
      }),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["clients"] });
      queryClient.invalidateQueries({ queryKey: ["families"] });
      onDone();
      onClose();
    },
  });
  const family = families.find((f) => String(f.id) === choice);
  const submit = async () => {
    const message = choice === "none"
      ? "They stay clients, without a family. A family head's login stops showing them."
      : family?.head
        ? `${family.head.name} leads ${family.name}. If ${family.head.name} has an investor login, it will show these clients' holdings too.`
        : "The first of them leads the family. A family head's investor login shows the whole family's holdings.";
    if (await confirm({ title: choice === "none" ? `Take ${ids.length} out of their family?` : `Move ${ids.length} into ${family?.name ?? (name.trim() || "a new family")}?`, message, confirmLabel: "Move" }))
      save.mutate();
  };
  return (
    <Modal title={`Family for ${ids.length} ${ids.length === 1 ? "client" : "clients"}`} open onClose={onClose}>
      <form className="space-y-3" onSubmit={(e) => { e.preventDefault(); submit(); }}>
        <ErrorNote error={save.error} />
        <Field label="Move them to">
          <Select value={choice} onChange={(e) => setChoice(e.target.value)}
            options={[{ value: "new", label: "A new family" }, ...families.map((f) => ({ value: f.id, label: f.name })), { value: "none", label: "No family (take them out)" }]} />
        </Field>
        {choice === "new" && <Field label="New family name"><Input required minLength={2} maxLength={160} value={name} onChange={(e) => setName(e.target.value)} /></Field>}
        <div className="flex justify-end gap-2">
          <Button type="button" onClick={onClose}>Cancel</Button>
          <Button variant="primary" disabled={save.isPending}>Continue</Button>
        </div>
      </form>
    </Modal>
  );
}
