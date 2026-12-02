"use client";

import { Badge } from "@/components/ui";

export type Rta = "CAMS" | "KFINTECH";
export type JobBrief = { id: number; status: string; attempts: number; error: string | null } | null;

export type UploadRow = {
  id: number; rta: Rta | "?"; file_type: string; filename: string; source: string; uploaded_at: string; uploaded_by: string | null;
  total_rows: number; imported: number; duplicates: number; errors: number; skipped: number; new_clients: number; new_folios: number;
  status: string; feed_kind: string | null; quarantined: number; stored_file_id: number | null; job_id: number | null; job: JobBrief;
  finished_at: string | null;
  /** Says waiting or reading, but its job is gone, dead or cancelled: nothing will finish it. */
  stuck?: boolean;
};

export const RTA_NAME: Record<string, string> = { CAMS: "CAMS", KFINTECH: "KFintech", "?": "Not known" };
export const SOURCE_NAME: Record<string, string> = { manual: "Upload", mailback: "Mailback", inbound: "Email" };

/** What each feed kind from the readers is, in words. */
export const FEED_NAME: Record<string, string> = {
  cams_wbr2: "CAMS transactions (WBR2)", cams_wbr2c: "CAMS transactions (WBR2C)", cams_wbr9: "CAMS investor master (WBR9)",
  cams_wbr49: "CAMS SIP register (WBR49)", cams_wbr77: "CAMS brokerage (WBR77)", kfin_txn_format1: "KFintech transactions (MFSD201)",
  kfin_txn_format2: "KFintech transactions", kfin_txn_detailed: "KFintech transactions (detailed)", kfin_txn_english: "KFintech transactions",
  kfin_mfsd307: "KFintech transactions (MFSD307)", kfin_master: "KFintech investor master", kfin_sip: "KFintech SIP register",
  kfin_brokerage: "KFintech brokerage", kfin_aum: "KFintech unit balances (AUM)", cas_pdf: "CAS statement", unknown: "Not recognised",
  mixed: "Several reports",
};
export const feedName = (kind: string | null) => (kind ? (FEED_NAME[kind] ?? kind) : "Not read yet");

const STATUS_WORD: Record<string, string> = {
  queued: "waiting", processing: "reading", processed: "imported", partial: "partly imported", failed: "failed",
  unknown: "not recognised", skipped: "left out", sent: "sent on", stuck: "stopped",
};
const STATUS_TONE: Record<string, "green" | "amber" | "red" | "grey" | "blue"> = {
  queued: "amber", processing: "blue", processed: "green", partial: "amber", failed: "red", unknown: "red", skipped: "grey", sent: "blue", stuck: "red",
};

export function StatusBadge({ status }: { status: string }) {
  return <Badge tone={STATUS_TONE[status] ?? "grey"}>{STATUS_WORD[status] ?? status}</Badge>;
}

export const isRunning = (u: { status: string; stuck?: boolean }) => (u.status === "queued" || u.status === "processing") && !u.stuck;

/** The status to show: an upload nothing will finish shows as stopped. */
export const statusOf = (u: { status: string; stuck?: boolean }) => (u.stuck ? "stuck" : u.status);

/** Minutes an upload has waited for the background worker. */
export function waitedMinutes(u: UploadRow): number {
  return (Date.now() - new Date(u.uploaded_at).getTime()) / 60000;
}

export function Counts({ u }: { u: UploadRow }) {
  const items: [string, number, string?][] = [
    ["Rows", u.total_rows], ["Imported", u.imported], ["Duplicates", u.duplicates], ["Set aside", u.quarantined, "amber"],
    ["Errors", u.errors, "red"], ["New clients", u.new_clients], ["New folios", u.new_folios],
  ];
  return (
    <div className="flex flex-wrap gap-x-6 gap-y-2">
      {items.map(([label, value, warn]) => (
        <div key={label}>
          <div className="text-xs text-muted">{label}</div>
          <div className={`num text-lg font-semibold ${value && warn === "red" ? "text-loss" : value && warn === "amber" ? "text-amber-700 dark:text-amber-300" : ""}`}>
            {value}
          </div>
        </div>
      ))}
    </div>
  );
}
