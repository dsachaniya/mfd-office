"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Download } from "lucide-react";
import Link from "next/link";
import { useState } from "react";
import { type ConsentNotice, NoticeText, type TermsStatus } from "@/components/consent-gate";
import { useConfirm } from "@/components/confirm";
import { DataTable, type Column } from "@/components/data-table";
import { Badge, Button, Card, ErrorNote, Field, Input, Loading, Modal, PageHeader, Stat, StatGrid } from "@/components/ui";
import { api } from "@/lib/api";
import { fmtDate } from "@/lib/format";
import { useIsPartner } from "../shared";

type Row = {
  id: number;
  purpose: string;
  label: string;
  notice_version: string;
  client_id: number | null;
  given_at: string | null;
  withdrawn_at: string | null;
  ended: null | "withdrawn" | "replaced" | "declined";
  channel: string;
};
type Terms = TermsStatus & { history: (Row & { by: string | null })[] };
type NoticePage = {
  current: ConsentNotice;
  versions: (ConsentNotice & { published_by: string | null })[];
  defaults: {
    grievance_name: string | null;
    grievance_email: string | null;
    grievance_phone: string | null;
  };
  firm_name: string;
  firm_name_changed: boolean;
  can_publish: boolean;
};
type Summary = {
  notice_version: number;
  published_at: string;
  investor_logins: number;
  on_current: number;
  purposes: {
    code: string;
    label: string;
    required: boolean;
    active: number;
    withdrawn: number;
  }[];
  recent: (Row & { client: string | null })[];
};

const when = (d: string | null) =>
  d
    ? new Date(d).toLocaleString("en-IN", {
        timeZone: "Asia/Kolkata",
        day: "2-digit",
        month: "short",
        year: "numeric",
        hour: "2-digit",
        minute: "2-digit",
      })
    : "–";

const status = (r: Row) =>
  r.ended === "withdrawn" ? (
    <Badge tone="red">withdrawn</Badge>
  ) : r.ended === "declined" ? (
    <Badge tone="grey">said no</Badge>
  ) : r.ended === "replaced" ? (
    <Badge tone="grey">replaced</Badge>
  ) : (
    <Badge tone="green">on</Badge>
  );

/** The firm's DPDP set-up: the Terms it accepted, its privacy notice to investors, their consents and the export. */
export default function PrivacySettings() {
  const partner = useIsPartner();
  const terms = useQuery({
    queryKey: ["consent", "terms"],
    queryFn: () => api.get<Terms>("/consent/terms"),
  });
  const notice = useQuery({
    queryKey: ["consent", "notice"],
    queryFn: () => api.get<NoticePage>("/consent/notice"),
  });
  const summary = useQuery({
    queryKey: ["consent", "summary"],
    queryFn: () => api.get<Summary>("/consent/summary"),
  });
  const [editing, setEditing] = useState(false);
  const [reading, setReading] = useState<number | null>(null);

  const download = () => {
    const link = document.createElement("a");
    link.href = "/api/consent/export.csv";
    link.rel = "noopener";
    link.click();
  };

  if (terms.isLoading || notice.isLoading) return <Loading />;

  const recentColumns: Column<Summary["recent"][number]>[] = [
    {
      key: "client",
      label: "Investor",
      mobile: "title",
      render: (r) =>
        r.client_id ? (
          <Link href={`/clients/${r.client_id}`} className="font-medium hover:text-brand">
            {r.client ?? `Client ${r.client_id}`}
          </Link>
        ) : (
          "–"
        ),
    },
    { key: "label", label: "Purpose" },
    {
      key: "notice_version",
      label: "Version",
      render: (r) => `v${r.notice_version}`,
    },
    {
      key: "given_at",
      label: "Recorded",
      render: (r) => when(r.given_at),
      value: (r) => r.given_at ?? "",
    },
    {
      key: "withdrawn_at",
      label: "Ended",
      render: (r) => when(r.withdrawn_at),
      value: (r) => r.withdrawn_at ?? "",
    },
    {
      key: "ended",
      label: "Status",
      mobile: "value",
      value: (r) => r.ended ?? "on",
      render: status,
    },
  ];
  const termsColumns: Column<Terms["history"][number]>[] = [
    { key: "label", label: "Document", mobile: "title" },
    { key: "notice_version", label: "Version" },
    { key: "by", label: "Accepted by", render: (r) => r.by ?? "–" },
    {
      key: "given_at",
      label: "When",
      mobile: "value",
      render: (r) => when(r.given_at),
      value: (r) => r.given_at ?? "",
    },
  ];
  const versionColumns: Column<NoticePage["versions"][number]>[] = [
    {
      key: "version",
      label: "Version",
      mobile: "title",
      render: (v) => `Version ${v.version}`,
    },
    {
      key: "published_at",
      label: "Published",
      render: (v) => when(v.published_at),
      value: (v) => v.published_at ?? "",
    },
    {
      key: "published_by",
      label: "By",
      render: (v) => v.published_by ?? "Built from the platform template",
    },
    {
      key: "grievance_email",
      label: "Privacy contact",
      render: (v) => [v.grievance_name, v.grievance_email, v.grievance_phone].filter(Boolean).join(" · ") || "–",
    },
    {
      key: "read",
      label: "",
      mobile: "value",
      render: (v) => (
        <Button small variant="ghost" onClick={() => setReading(v.version)}>
          Read
        </Button>
      ),
    },
  ];

  const s = summary.data;
  const n = notice.data;
  const t = terms.data;

  return (
    <>
      <PageHeader
        title="Privacy and consent"
        hint="Under the DPDP Act your firm is the Data Fiduciary for its clients' data. Investors see your notice and choose, purpose by purpose, what their data may be used for."
      >
        {partner && (
          <Button onClick={download}>
            <Download size={15} aria-hidden /> Export consents
          </Button>
        )}
      </PageHeader>
      <ErrorNote error={terms.error ?? notice.error ?? summary.error} />

      <div className="space-y-4">
        {s && (
          <StatGrid>
            <Stat label="Notice in force" value={`Version ${s.notice_version}`} sub={`published ${fmtDate(s.published_at)}`} />
            <Stat label="Investors with a login" value={s.investor_logins} />
            <Stat
              label="Agreed to this version"
              value={s.on_current}
              sub={s.investor_logins ? `of ${s.investor_logins}` : undefined}
            />
            <Stat
              label="Said no to marketing"
              value={s.purposes.find((p) => p.code === "marketing")?.withdrawn ?? 0}
              sub="no campaign mail goes to them"
            />
          </StatGrid>
        )}

        <div className="grid items-start gap-4 lg:grid-cols-2">
          {n && (
            <Card
              title={`Privacy notice, version ${n.current.version}`}
              action={
                n.can_publish ? (
                  <Button small variant="primary" onClick={() => setEditing(true)}>
                    Publish a new version
                  </Button>
                ) : undefined
              }
            >
              {n.firm_name_changed && (
                <p className="mb-3 rounded-xl border border-amber-500/25 bg-amber-500/10 px-3 py-2.5 text-sm text-amber-800 dark:text-amber-200">
                  This notice names the firm as {n.current.firm_name}; it is now {n.firm_name}. Publish a new version so investors
                  see the right name.
                </p>
              )}
              <dl className="grid gap-x-4 gap-y-2 text-sm sm:grid-cols-[auto_1fr]">
                <dt className="text-muted">Published</dt>
                <dd>{when(n.current.published_at)}</dd>
                <dt className="text-muted">Privacy contact</dt>
                <dd>
                  {[n.current.grievance_name, n.current.grievance_email, n.current.grievance_phone].filter(Boolean).join(" · ") ||
                    "None given: investors are told to ask their relationship manager"}
                </dd>
                <dt className="text-muted">Purposes</dt>
                <dd>{n.current.purposes.map((p) => p.label).join(", ")}</dd>
              </dl>
              <p className="mt-3 text-xs text-muted">
                The words come from the platform&apos;s template with your firm&apos;s name and contact. A new version asks every
                investor again the next time they open the app.
              </p>
            </Card>
          )}

          {t && (
            <Card title="Terms of Service and Data Processing Agreement">
              <p className="mb-3 text-sm">
                {t.accepted ? (
                  <>
                    Accepted by {t.accepted_by ?? "a partner"} on {when(t.accepted_at)}: Terms version {t.terms_version},
                    agreement version {t.dpa_version}.
                  </>
                ) : (
                  "Not yet accepted for the current version."
                )}{" "}
                <a href="/terms" target="_blank" rel="noopener" className="text-brand hover:underline">
                  Terms
                </a>{" "}
                ·{" "}
                <a href="/dpa" target="_blank" rel="noopener" className="text-brand hover:underline">
                  Agreement
                </a>
              </p>
              <DataTable
                rows={t.history}
                columns={termsColumns}
                rowKey={(r) => r.id}
                empty="Nothing accepted yet."
                pageSize={6}
              />
            </Card>
          )}
        </div>

        {s && (
          <Card title="Consent by purpose">
            <DataTable
              rows={s.purposes}
              rowKey={(p) => p.code}
              columns={[
                {
                  key: "label",
                  label: "Purpose",
                  mobile: "title",
                  render: (p) => (p.required ? `${p.label} (needed to use the app)` : p.label),
                },
                {
                  key: "active",
                  label: "Investors agreed",
                  align: "right",
                  mobile: "value",
                },
                {
                  key: "withdrawn",
                  label: "Said no or withdrew",
                  align: "right",
                },
              ]}
            />
          </Card>
        )}

        {s && (
          <Card title="Latest changes">
            <DataTable
              rows={s.recent}
              columns={recentColumns}
              rowKey={(r) => r.id}
              empty="No investor has made a choice yet."
              pageSize={10}
            />
          </Card>
        )}

        {n && (
          <Card title="Notice versions">
            <DataTable rows={n.versions} columns={versionColumns} rowKey={(v) => v.id} pageSize={6} />
          </Card>
        )}
      </div>

      {n && editing && <PublishNotice open onClose={() => setEditing(false)} page={n} />}
      <ReadNotice version={reading} onClose={() => setReading(null)} />
    </>
  );
}

function PublishNotice({ open, onClose, page }: { open: boolean; onClose: () => void; page: NoticePage }) {
  const client = useQueryClient();
  const { confirm, dialog } = useConfirm();
  const start = () => ({
    grievance_name: page.current.grievance_name ?? page.defaults.grievance_name ?? "",
    grievance_email: page.current.grievance_email ?? page.defaults.grievance_email ?? "",
    grievance_phone: page.current.grievance_phone ?? page.defaults.grievance_phone ?? "",
  });
  // mounted on each opening, so the form starts from the version in force
  const [form, setForm] = useState(start);
  const publish = useMutation({
    meta: { toast: "Published" },
    mutationFn: () => api.post<ConsentNotice>("/consent/notice", form),
    onSuccess: () => {
      client.invalidateQueries({ queryKey: ["consent"] });
      onClose();
    },
  });
  const set = (k: keyof typeof form) => (e: React.ChangeEvent<HTMLInputElement>) =>
    setForm((f) => ({ ...f, [k]: e.target.value }));
  const go = async () => {
    const yes = await confirm({
      title: `Publish version ${page.current.version + 1}?`,
      message:
        "Every investor will be asked to read the notice and choose again the next time they open the app. Earlier versions stay on record.",
      confirmLabel: "Publish",
    });
    if (yes) publish.mutate();
  };

  return (
    <Modal title="Publish a new notice version" open={open} onClose={onClose}>
      <p className="mb-4 text-sm text-muted">
        The notice names {page.firm_name} and the person investors can contact about their data. Give an email address or a phone
        number, or both.
      </p>
      <div className="space-y-3">
        <Field label="Contact person (optional)" hint="Your grievance officer, or whoever answers privacy questions">
          <Input value={form.grievance_name} onChange={set("grievance_name")} maxLength={160} />
        </Field>
        <Field label="Email">
          <Input type="email" value={form.grievance_email} onChange={set("grievance_email")} maxLength={200} />
        </Field>
        <Field label="Phone">
          <Input type="tel" value={form.grievance_phone} onChange={set("grievance_phone")} maxLength={30} />
        </Field>
      </div>
      <ErrorNote error={publish.error} />
      <div className="mt-5 flex flex-col-reverse gap-2 lg:flex-row lg:justify-end">
        <Button onClick={onClose} className="w-full lg:w-auto">
          Cancel
        </Button>
        <Button
          variant="primary"
          onClick={go}
          disabled={publish.isPending || !(form.grievance_email.trim() || form.grievance_phone.trim())}
          className="w-full lg:w-auto"
        >
          {publish.isPending ? "Publishing…" : "Publish"}
        </Button>
      </div>
      {dialog}
    </Modal>
  );
}

function ReadNotice({ version, onClose }: { version: number | null; onClose: () => void }) {
  const { data, isLoading } = useQuery({
    queryKey: ["consent", "notice", version],
    queryFn: () => api.get<ConsentNotice>(`/consent/notice/${version}`),
    enabled: version !== null,
  });
  return (
    <Modal title={version ? `Notice version ${version}` : "Notice"} open={version !== null} onClose={onClose} wide>
      {isLoading || !data ? (
        <Loading />
      ) : (
        <>
          <p className="mb-4 text-xs text-muted">
            As published on {when(data.published_at)}, from {data.firm_name}.
          </p>
          {data.content && <NoticeText sections={data.content} />}
        </>
      )}
    </Modal>
  );
}
