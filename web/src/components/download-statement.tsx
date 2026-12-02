"use client";

import { useQuery } from "@tanstack/react-query";
import { Download, Lock } from "lucide-react";
import { useState } from "react";
import { api, qs } from "@/lib/api";
import { Button, ErrorNote } from "./ui";

/** What /api/reports/statements says can be made. */
export type StatementKind = {
  key: string;
  label: string;
  description: string;
  /** as_on: a date · range: two dates · fy: a financial year · now: today */
  period: "as_on" | "range" | "fy" | "now";
  one_client: boolean;
  needs_subject: boolean;
};

export type StatementsOverview = {
  kinds: StatementKind[];
  years: string[];
  frequencies: { value: string; label: string }[];
  branding: { name: string; brand_color: string; has_logo: boolean; arn: string | null };
  disclaimer: string;
  custom_disclaimer: boolean;
  default_disclaimer: string;
  can_edit: boolean;
  mail_simulated: boolean;
};

export function useStatements() {
  return useQuery({ queryKey: ["statements"], queryFn: () => api.get<StatementsOverview>("/reports/statements"), staleTime: 60_000 });
}

type Params = Record<string, string | number | boolean | null | undefined>;

/** Fetch a PDF from the API and hand it to the browser as a download; errors come back as text. */
export async function saveStatement(path: string, params: Params): Promise<void> {
  const res = await fetch(`/api${path}${qs(params)}`, { credentials: "include" });
  if (!res.ok) {
    let message = res.statusText || "The statement could not be made";
    try {
      const data = await res.json();
      if (typeof data.detail === "string") message = data.detail;
    } catch {}
    throw new Error(message);
  }
  const name = /filename="([^"]+)"/.exec(res.headers.get("Content-Disposition") ?? "")?.[1] ?? "statement.pdf";
  const url = URL.createObjectURL(await res.blob());
  const a = document.createElement("a");
  a.href = url;
  a.download = name;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 10_000);
}

/**
 * A button that downloads one branded PDF statement.
 *
 *   <DownloadStatement kind="valuation" params={{ client_id: 7, as_on: "2026-11-30" }} />
 *   <DownloadStatement kind="tax_package" params={{ client_id: 7, fy: "2025-26" }} protect label="Tax package (PDF)" />
 *
 * `params` are the statement's query parameters (client_id or family_id, arn_id, held, as_on, start, end, fy).
 * With `protect` the PDF opens only with the PAN (the family head's for a family). A refusal (no PAN on file,
 * a statement that needs one client) shows under the button.
 */
export function DownloadStatement({ kind, params, protect, label, small = true, variant = "outline", path }: {
  kind: string;
  params: Params;
  protect?: boolean;
  label?: string;
  small?: boolean;
  variant?: "primary" | "outline";
  /** Another PDF path under /reports/statements (an emailed statement again), in place of `{kind}.pdf`. */
  path?: string;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const go = async () => {
    setBusy(true);
    setError(null);
    try {
      await saveStatement(path ?? `/reports/statements/${kind}.pdf`, { ...params, protect: protect ? "true" : undefined });
    } catch (e) {
      setError(e);
    } finally {
      setBusy(false);
    }
  };
  return (
    <span className="inline-flex flex-col items-start gap-1">
      <Button variant={variant} small={small} onClick={go} disabled={busy} aria-label={label ?? "Download PDF"}>
        {protect ? <Lock size={14} /> : <Download size={14} />}
        {busy ? "Preparing…" : (label ?? "PDF")}
      </Button>
      {error ? (
        <span className="max-w-72">
          <ErrorNote error={error} />
        </span>
      ) : null}
    </span>
  );
}
