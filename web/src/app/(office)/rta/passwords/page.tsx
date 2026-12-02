"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ArrowLeft, FlaskConical, KeyRound, Trash2 } from "lucide-react";
import Link from "next/link";
import { useRef, useState } from "react";
import { ConfirmModal } from "@/components/confirm";
import { type Column, DataTable } from "@/components/data-table";
import { Badge, Button, Card, ErrorNote, Field, Input, Loading, Modal, PageHeader, Select } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate } from "@/lib/format";
import { RTA_NAME } from "../shared";

type Password = { id: number; rta: "CAMS" | "KFINTECH" | "ANY"; label: string; hint: string; created_at: string; created_by: string | null; last_used_at: string | null };
type TestResult = { opens: boolean | null; message: string; tables: number };

const RTA_OPTIONS = [
  { value: "ANY", label: "Either registrar" },
  { value: "CAMS", label: "CAMS" },
  { value: "KFINTECH", label: "KFintech" },
];

function TestDialog({ p, onClose }: { p: Password; onClose: () => void }) {
  const input = useRef<HTMLInputElement>(null);
  const [file, setFile] = useState<File | null>(null);
  const test = useMutation({
    mutationFn: () => {
      const body = new FormData();
      body.append("file", file!);
      return api.post<TestResult>(`/rta/passwords/${p.id}/test`, body);
    },
  });
  const r = test.data;
  return (
    <Modal title={`Test “${p.label}”`} open onClose={onClose}>
      <div className="space-y-3 text-sm">
        <p className="text-muted">Choose a zip the registrar sent. It is only opened to check the password; nothing is imported or kept.</p>
        <Field label="File">
          <input ref={input} type="file" aria-label="File to test" onChange={(e) => {
            test.reset();
            setFile(e.target.files?.[0] ?? null);
          }}
            className="block w-full text-sm file:mr-3 file:h-9 file:rounded-lg file:border file:border-line file:bg-surface file:px-3 file:text-sm" />
        </Field>
        <ErrorNote error={test.error} />
        {r && (
          <div className="flex items-start gap-2 rounded-xl border border-line px-3 py-2.5">
            <Badge tone={r.opens === true ? "green" : r.opens === false ? "red" : "grey"}>
              {r.opens === true ? "opens" : r.opens === false ? "does not open" : "no answer"}
            </Badge>
            <span>{r.message}</span>
          </div>
        )}
        <div className="flex justify-end gap-2">
          <Button onClick={onClose}>Close</Button>
          <Button variant="primary" disabled={!file || test.isPending} onClick={() => test.mutate()}>
            <FlaskConical size={15} /> {test.isPending ? "Testing…" : "Test"}
          </Button>
        </div>
      </div>
    </Modal>
  );
}

export default function PasswordsPage() {
  const queryClient = useQueryClient();
  const [rta, setRta] = useState("ANY");
  const [label, setLabel] = useState("");
  const [password, setPassword] = useState("");
  const [testing, setTesting] = useState<Password | null>(null);
  const [deleting, setDeleting] = useState<Password | null>(null);

  const { data, error, isLoading } = useQuery({ queryKey: ["rta", "passwords"], queryFn: () => api.get<Password[]>("/rta/passwords") });
  const add = useMutation({
    mutationFn: () => api.post<Password>("/rta/passwords", { rta, label: label.trim(), password }),
    onSuccess: () => {
      setLabel("");
      setPassword("");
      queryClient.invalidateQueries({ queryKey: ["rta", "passwords"] });
    },
    meta: { toast: "Password saved" },
  });
  const remove = useMutation({
    mutationFn: (id: number) => api.del(`/rta/passwords/${id}`),
    onSuccess: () => {
      setDeleting(null);
      queryClient.invalidateQueries({ queryKey: ["rta", "passwords"] });
    },
    meta: { toast: "Password deleted" },
  });

  const columns: Column<Password>[] = [
    { key: "label", label: "Name", mobile: "title", render: (p) => <span className="font-medium">{p.label}</span> },
    { key: "rta", label: "For", render: (p) => (p.rta === "ANY" ? "Either registrar" : RTA_NAME[p.rta]) },
    { key: "hint", label: "Password", render: (p) => <span className="num tracking-wider">••••••{p.hint}</span> },
    { key: "last_used_at", label: "Last opened a file", render: (p) => (p.last_used_at ? fmtDate(p.last_used_at) : "not yet") },
    { key: "created_at", label: "Added", render: (p) => `${fmtDate(p.created_at)}${p.created_by ? ` by ${p.created_by}` : ""}`, mobile: "detail" },
    { key: "actions", label: "", mobile: "value", value: () => "",
      render: (p) => (
        <span className="flex justify-end gap-1">
          <Button small onClick={() => setTesting(p)}><FlaskConical size={13} /> Test</Button>
          <Button small variant="danger" aria-label={`Delete ${p.label}`} onClick={() => setDeleting(p)}><Trash2 size={13} /></Button>
        </span>
      ) },
  ];

  return (
    <>
      <Link href="/rta" className="mb-2 inline-flex items-center gap-1 text-sm text-muted hover:text-brand">
        <ArrowLeft size={14} /> RTA files
      </Link>
      <PageHeader title="Zip passwords" hint="Registrars send mailback files as password-protected zips. Save the passwords here and every upload tries them." />

      <div className="mb-5 grid gap-4 lg:grid-cols-[2fr_3fr]">
        <Card title="Add a password">
          <form
            className="space-y-3"
            onSubmit={(e) => {
              e.preventDefault();
              add.mutate();
            }}
          >
            <Field label="Name" hint="So you can tell them apart, for example “CAMS mailback”.">
              <Input value={label} onChange={(e) => setLabel(e.target.value)} maxLength={80} required />
            </Field>
            <Field label="Registrar">
              <Select aria-label="Registrar" value={rta} onChange={(e) => setRta(e.target.value)} options={RTA_OPTIONS} />
            </Field>
            <Field label="Password" hint="Kept encrypted. After saving, only its last two characters are ever shown.">
              <Input type="password" autoComplete="off" value={password} onChange={(e) => setPassword(e.target.value)} maxLength={200} required />
            </Field>
            <ErrorNote error={add.error} />
            <Button variant="primary" type="submit" disabled={!label.trim() || !password || add.isPending}>
              <KeyRound size={15} /> {add.isPending ? "Saving…" : "Save password"}
            </Button>
          </form>
        </Card>

        <div>
          <ErrorNote error={error} />
          {isLoading || !data ? (
            !error && <Loading />
          ) : (
            <DataTable rows={data} columns={columns} rowKey={(p) => p.id} empty="No password is saved yet." />
          )}
          <p className="mt-3 text-xs text-muted">
            A password cannot be read back or changed: to change one, add the new one and delete the old. Passwords belong to this firm only and are
            never tried on another firm&apos;s files.
          </p>
        </div>
      </div>

      {testing && <TestDialog p={testing} onClose={() => setTesting(null)} />}
      <ConfirmModal
        title="Delete this password?"
        open={!!deleting}
        onClose={() => setDeleting(null)}
        onConfirm={() => deleting && remove.mutate(deleting.id)}
        busy={remove.isPending}
        confirmLabel="Delete password"
        cancelLabel="Keep it"
        danger
        message={
          <div className="space-y-3">
            <p>
              Files protected with “{deleting?.label}” will no longer open until the password is added again. Uploads already imported stay as they are.
            </p>
            <ErrorNote error={remove.error} />
          </div>
        }
      />
    </>
  );
}
