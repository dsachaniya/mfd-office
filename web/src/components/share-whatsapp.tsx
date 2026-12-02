"use client";

import { useMutation, useQuery } from "@tanstack/react-query";
import { Copy, ExternalLink, MessageCircle } from "lucide-react";
import { useState } from "react";
import { api } from "@/lib/api";
import { Button, ErrorNote, Field, Modal, Notice, Select, Textarea } from "./ui";

export type ShareAttach = "none" | "portfolio" | "document";
export type ShareResult = {
  url: string;
  text: string;
  number: string | null;
  number_masked: string | null;
  no_number: boolean;
  link: { id: number; url: string; expires_at: string; kind: string } | null;
};
type DocumentRow = { id: number; title: string; category_label: string };
type Status = { whatsapp: { link_days: number } };

/** The click-to-chat link: WhatsApp opens with `text` typed in, to `number` (country code and digits) or to a contact the person picks. */
export function waMeUrl(number: string | null | undefined, text: string): string {
  return `https://wa.me/${number ?? ""}?text=${encodeURIComponent(text)}`;
}

type Props = {
  /** The client it goes to; leave out for a message to anyone (no report link then). */
  clientId?: number | null;
  clientName?: string;
  /** What the message box starts with; {{client_name}} and {{firm_name}} are filled in. */
  defaultText?: string;
  /** What to link, to start with. */
  defaultAttach?: ShareAttach;
  documentId?: number | null;
  /** "greeting" counts as marketing (needs the investor's consent where asked); "message" is service. */
  kind?: "message" | "greeting";
};

/**
 * Opens WhatsApp (app or WhatsApp Web) with a message typed in and, if chosen, a secret link to the client's
 * portfolio statement or one of their documents. Nothing is sent from here: the person presses send in WhatsApp.
 */
export function ShareWhatsAppModal({ open, onClose, ...props }: Props & { open: boolean; onClose: () => void }) {
  return (
    <Modal title={props.clientName ? `Share with ${props.clientName} on WhatsApp` : "Share on WhatsApp"} open={open} onClose={onClose}>
      {open && <ShareForm {...props} onDone={onClose} />}
    </Modal>
  );
}

/** A button that opens the share dialog. */
export function ShareWhatsAppButton({ label = "WhatsApp", small = true, className, ...props }: Props & { label?: string; small?: boolean; className?: string }) {
  const [open, setOpen] = useState(false);
  return (
    <>
      <Button small={small} className={className} onClick={() => setOpen(true)} aria-label={`Share on WhatsApp${props.clientName ? ` with ${props.clientName}` : ""}`}>
        <MessageCircle size={14} /> {label}
      </Button>
      <ShareWhatsAppModal open={open} onClose={() => setOpen(false)} {...props} />
    </>
  );
}

function ShareForm({ clientId, defaultText, defaultAttach = "none", documentId, kind = "message", onDone }: Props & { onDone: () => void }) {
  const [text, setText] = useState(defaultText ?? (clientId ? "Hello {{client_name}},\n\n" : ""));
  const [attach, setAttach] = useState<ShareAttach>(clientId ? defaultAttach : "none");
  const [doc, setDoc] = useState<string>(documentId ? String(documentId) : "");
  const [copied, setCopied] = useState(false);

  const status = useQuery({ queryKey: ["whatsapp", "status"], queryFn: () => api.get<Status>("/whatsapp/status"), staleTime: 600_000 });
  const docs = useQuery({
    queryKey: ["documents", "client", clientId],
    queryFn: () => api.get<DocumentRow[]>("/documents", { client_id: clientId }),
    enabled: !!clientId && attach === "document",
  });

  const share = useMutation({
    mutationFn: () =>
      api.post<ShareResult>("/whatsapp/share", {
        client_id: clientId ?? null,
        text,
        attach,
        document_id: attach === "document" && doc ? Number(doc) : null,
        kind,
      }),
  });

  const openWhatsApp = () => {
    // open the window inside the click, so a popup blocker lets it through; point it at WhatsApp once the link is made
    const win = window.open("about:blank", "_blank");
    if (win) win.opener = null;
    share.mutate(undefined, {
      onSuccess: (r) => {
        if (win) win.location.href = r.url;
        else window.location.href = r.url;
      },
      onError: () => win?.close(),
    });
  };

  const copy = async (value: string) => {
    try {
      await navigator.clipboard.writeText(value);
      setCopied(true);
      setTimeout(() => setCopied(false), 1500);
    } catch {
      setCopied(false);
    }
  };

  const days = status.data?.whatsapp.link_days ?? 7;
  const result = share.data;
  const ready = text.trim().length > 0 || attach !== "none";
  const docOptions = docs.data ?? [];

  return (
    <div className="space-y-4">
      <ErrorNote error={share.error} />
      <Field label="Message" hint="{{client_name}} and {{firm_name}} are filled in for you.">
        <Textarea rows={5} value={text} maxLength={1500} onChange={(e) => {
            setText(e.target.value);
            share.reset();
          }} />
      </Field>
      {clientId ? (
        <div className="grid gap-3 lg:grid-cols-2">
          <Field label="Add a link" hint={attach === "none" ? undefined : `The link works for ${days} days. You can withdraw it on Engage → WhatsApp.`}>
            <Select
              value={attach}
              onChange={(e) => {
                setAttach(e.target.value as ShareAttach);
                share.reset();
              }}
              options={[
                { value: "none", label: "No link" },
                { value: "portfolio", label: "Portfolio statement" },
                { value: "document", label: "A document from their vault" },
              ]}
            />
          </Field>
          {attach === "document" && (
            <Field label="Document" hint={docs.isSuccess && !docOptions.length ? "This client has no documents yet." : undefined}>
              <Select
                value={doc}
                onChange={(e) => {
                  setDoc(e.target.value);
                  share.reset();
                }}
                options={[{ value: "", label: docs.isLoading ? "Loading…" : "Choose a document" }, ...docOptions.map((d) => ({ value: d.id, label: `${d.title} (${d.category_label})` }))]}
              />
            </Field>
          )}
        </div>
      ) : null}

      {result && (
        <div className="space-y-2 rounded-xl border border-line bg-surface-2 p-3 text-sm">
          {result.no_number && <Notice>This client has no valid mobile number, so WhatsApp will ask whom to send it to.</Notice>}
          <p className="text-muted">
            WhatsApp opened{result.number_masked ? ` for ${result.number_masked}` : ""}. Press send there. Nothing is sent from this office.
          </p>
          <div className="flex flex-wrap gap-2">
            <a href={result.url} target="_blank" rel="noopener noreferrer" className="inline-flex h-9 items-center gap-1.5 rounded-xl border border-line bg-surface px-3 text-xs font-medium hover:border-brand/40">
              <ExternalLink size={14} /> Open WhatsApp again
            </a>
            <Button small onClick={() => copy(result.text)}>
              <Copy size={14} /> {copied ? "Copied" : "Copy the message"}
            </Button>
          </div>
        </div>
      )}

      <div className="flex flex-col-reverse gap-2 lg:flex-row lg:justify-end">
        <Button onClick={onDone} className="w-full lg:w-auto">
          {result ? "Done" : "Cancel"}
        </Button>
        <Button
          variant="primary"
          onClick={openWhatsApp}
          disabled={!ready || share.isPending || !!result || (attach === "document" && !doc)}
          className="w-full lg:w-auto"
        >
          <MessageCircle size={15} /> {share.isPending ? "Preparing…" : "Open WhatsApp"}
        </Button>
      </div>
    </div>
  );
}
