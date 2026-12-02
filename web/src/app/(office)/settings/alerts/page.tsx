"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import clsx from "clsx";
import { useState } from "react";
import { Badge, Button, Card, ErrorNote, Field, Input, Loading, PageHeader, Select } from "@/components/ui";
import { api } from "@/lib/api";
import { PartnerOnly } from "../shared";

type FieldDef = { name: string; label: string; type: "int" | "bool"; min: number; max: number; unit: string };
type Rule = {
  kind: string; label: string; description: string; group: string; enabled: boolean;
  params: Record<string, number | boolean>; defaults: Record<string, number | boolean>; fields: FieldDef[];
  investor: boolean; auto_resolve: boolean;
};
type Member = { id: number; name: string; role: string; digest: Digest };
type Digest = "all" | "mine" | "off";
type Settings = { rules: Rule[]; digest: Digest; team: Member[]; can_edit: boolean };

const DIGESTS: { value: Digest; label: string }[] = [
  { value: "all", label: "Every open alert" },
  { value: "mine", label: "Only alerts assigned to me" },
  { value: "off", label: "No morning email" },
];
const DIGEST_WORD: Record<Digest, string> = { all: "Every open alert", mine: "Only theirs", off: "None" };
const GROUP_ORDER = ["SIPs", "Maturities", "Renewals", "Clients", "Data"];

export default function AlertSettingsPage() {
  const client = useQueryClient();
  const { data, error, isLoading } = useQuery({ queryKey: ["alerts", "settings"], queryFn: () => api.get<Settings>("/alerts/settings") });
  const saveDigest = useMutation({
    meta: { toast: "Saved" },
    mutationFn: (digest: Digest) => api.put<{ digest: Digest }>("/alerts/settings/prefs", { digest }),
    onSuccess: () => client.invalidateQueries({ queryKey: ["alerts", "settings"] }),
  });

  if (isLoading) return <Loading />;
  if (error || !data) return <ErrorNote error={error ?? "No data"} />;
  const groups = [...new Set([...GROUP_ORDER, ...data.rules.map((r) => r.group)])].filter((g) => data.rules.some((r) => r.group === g));

  return (
    <>
      <PageHeader title="Alerts" hint="Which alerts the morning check raises, how far ahead it warns, and the morning email." />
      {!data.can_edit && <PartnerOnly />}
      <Card title="Your morning email">
        <div className="grid gap-4 lg:grid-cols-[minmax(0,20rem)_1fr] lg:items-end">
          <Field label="Each morning, email me" hint="Sent only when something is open. Alerts can be assigned on the Alerts page.">
            <Select value={data.digest} onChange={(e) => saveDigest.mutate(e.target.value as Digest)} disabled={saveDigest.isPending} options={DIGESTS} />
          </Field>
          {data.team.length > 1 && (
            <div className="text-sm">
              <p className="mb-1 text-xs font-medium text-muted">The team</p>
              <ul className="flex flex-wrap gap-x-4 gap-y-1">
                {data.team.map((m) => (
                  <li key={m.id}>
                    {m.name}: <span className="text-muted">{DIGEST_WORD[m.digest]}</span>
                  </li>
                ))}
              </ul>
            </div>
          )}
        </div>
        <ErrorNote error={saveDigest.error} />
      </Card>
      {groups.map((g) => (
        <Card key={g} title={g} className="mt-4">
          <ul className="divide-y divide-line">
            {data.rules.filter((r) => r.group === g).map((r) => (
              <RuleRow key={r.kind} rule={r} canEdit={data.can_edit} />
            ))}
          </ul>
        </Card>
      ))}
      <p className="mt-3 text-xs text-muted">
        The check runs every morning for the whole firm. Emails to investors are off unless switched on here, and go only for new alerts.
      </p>
    </>
  );
}

function RuleRow({ rule, canEdit }: { rule: Rule; canEdit: boolean }) {
  const client = useQueryClient();
  const [enabled, setEnabled] = useState(rule.enabled);
  const [params, setParams] = useState<Record<string, number | boolean | "">>(rule.params);
  const dirty = enabled !== rule.enabled || rule.fields.some((f) => params[f.name] !== rule.params[f.name]);
  const save = useMutation({
    meta: { toast: "Saved" },
    mutationFn: () => {
      const changed = Object.fromEntries(rule.fields.filter((f) => params[f.name] !== rule.params[f.name]).map((f) => [f.name, params[f.name]]));
      return api.put<Rule>(`/alerts/settings/rules/${rule.kind}`, { enabled, ...(Object.keys(changed).length ? { params: changed } : {}) });
    },
    onSuccess: (r) => {
      setEnabled(r.enabled);
      setParams(r.params);
      client.invalidateQueries({ queryKey: ["alerts"] });
    },
  });
  const ints = rule.fields.filter((f) => f.type === "int");
  const bools = rule.fields.filter((f) => f.type === "bool");

  return (
    <li className="py-3.5 first:pt-1 last:pb-1">
      <div className="flex flex-col gap-3 lg:flex-row lg:items-start lg:justify-between">
        <label className={clsx("flex min-w-0 items-start gap-3", canEdit && "cursor-pointer")}>
          <input
            type="checkbox"
            className="mt-1 h-4 w-4 shrink-0 accent-brand"
            checked={enabled}
            disabled={!canEdit}
            onChange={(e) => setEnabled(e.target.checked)}
            aria-label={`${rule.label}: ${enabled ? "on" : "off"}`}
          />
          <span className="min-w-0">
            <span className="flex flex-wrap items-center gap-1.5 font-medium">
              {rule.label}
              {rule.investor && <Badge tone="blue">Investor sees it</Badge>}
              {rule.auto_resolve && <Badge tone="grey">Closes by itself</Badge>}
            </span>
            <span className="mt-0.5 block text-sm text-muted">{rule.description}</span>
          </span>
        </label>
        <div className="flex flex-wrap items-end gap-3 lg:shrink-0 lg:justify-end">
          {ints.map((f) => (
            <Field key={f.name} label={f.unit ? `${f.label} (${f.unit})` : f.label} className="w-full lg:w-40">
              <Input
                type="number"
                inputMode="numeric"
                min={f.min}
                max={f.max}
                disabled={!canEdit || !enabled}
                value={params[f.name] === "" ? "" : String(params[f.name] ?? "")}
                onChange={(e) => setParams((p) => ({ ...p, [f.name]: e.target.value === "" ? "" : Number(e.target.value) }))}
              />
            </Field>
          ))}
          {bools.map((f) => (
            <label key={f.name} className="flex h-11 items-center gap-2 text-sm lg:h-9">
              <input
                type="checkbox"
                className="h-4 w-4 accent-brand"
                checked={params[f.name] === true}
                disabled={!canEdit || !enabled}
                onChange={(e) => setParams((p) => ({ ...p, [f.name]: e.target.checked }))}
              />
              {f.label}
            </label>
          ))}
          {canEdit && (
            <Button small variant={dirty ? "primary" : "outline"} disabled={!dirty || save.isPending || ints.some((f) => params[f.name] === "")} onClick={() => save.mutate()}>
              Save
            </Button>
          )}
        </div>
      </div>
      <ErrorNote error={save.error} />
    </li>
  );
}
