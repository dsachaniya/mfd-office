"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { Button, Card, ErrorNote, Field, Input } from "@/components/ui";
import { api } from "@/lib/api";
import { useMe } from "@/lib/session";

type Branding = { slug: string | null; logo: string | null; name: string };
const MAX_LOGO_BYTES = 280 * 1024;

/** The firm's logo and the sign-in link it hands to clients. */
export function WhiteLabel() {
  const client = useQueryClient();
  const { data: me } = useMe();
  const partner = me?.role === "partner";
  const { data } = useQuery({ queryKey: ["branding"], queryFn: () => api.get<Branding>("/branding") });
  const [typed, setSlug] = useState<string | null>(null);
  const slug = typed ?? data?.slug ?? "";
  const [fileError, setFileError] = useState<string | null>(null);
  const [copied, setCopied] = useState(false);

  const save = useMutation({
    meta: { toast: "Saved" },
    mutationFn: (body: { slug?: string; logo?: string }) => api.put<Branding>("/branding", body),
    onSuccess: () => {
      client.invalidateQueries({ queryKey: ["branding"] });
      client.invalidateQueries({ queryKey: ["me"] });
    },
  });

  function pickLogo(file: File | undefined) {
    setFileError(null);
    if (!file) return;
    if (!["image/png", "image/jpeg", "image/webp"].includes(file.type)) return setFileError("Use a PNG, JPEG or WebP image.");
    if (file.size > MAX_LOGO_BYTES) return setFileError("The image must be under 280 KB.");
    const reader = new FileReader();
    reader.onload = () => save.mutate({ logo: String(reader.result) });
    reader.readAsDataURL(file);
  }

  const link = data?.slug && typeof window !== "undefined" ? `${window.location.origin}/p/${data.slug}` : null;

  return (
    <div className="mt-5 grid gap-5 lg:grid-cols-2">
      <Card title="Your logo">
        <ErrorNote error={fileError ?? (save.variables?.logo !== undefined ? save.error : null)} />
        <div className="flex items-center gap-4">
          <div className="flex h-20 w-20 items-center justify-center rounded-xl border border-line bg-canvas">
            {/* eslint-disable-next-line @next/next/no-img-element */}
            {data?.logo ? <img src={data.logo} alt="Logo" className="max-h-16 max-w-16 object-contain" /> : <span className="text-xs text-muted">No logo</span>}
          </div>
          {partner && (
            <div className="space-y-2">
              <input type="file" accept="image/png,image/jpeg,image/webp" aria-label="Logo file" onChange={(e) => pickLogo(e.target.files?.[0])} className="block text-sm" />
              {data?.logo && <Button small onClick={() => save.mutate({ logo: "" })}>Remove logo</Button>}
            </div>
          )}
        </div>
        <p className="mt-3 text-xs text-muted">Shown beside your firm&apos;s name in the menu and on your clients&apos; sign-in page. Square images work best.</p>
      </Card>
      <Card title="Your clients' sign-in link">
        <form className="space-y-3" onSubmit={(e) => { e.preventDefault(); save.mutate({ slug: slug.trim().toLowerCase() }); }}>
          <ErrorNote error={save.variables?.slug !== undefined ? save.error : null} />
          <Field label="Link name" hint="3 to 40 lowercase letters, digits or hyphens">
            <Input value={slug} disabled={!partner} onChange={(e) => setSlug(e.target.value)} pattern="[a-z0-9][a-z0-9\-]{1,38}[a-z0-9]" placeholder="your-firm" />
          </Field>
          {link && (
            <div className="flex items-center gap-2 rounded-lg bg-canvas px-3 py-2 text-sm">
              <span className="flex-1 truncate">{link}</span>
              <Button small type="button" onClick={() => navigator.clipboard.writeText(link).then(() => setCopied(true))}>{copied ? "Copied" : "Copy"}</Button>
            </div>
          )}
          {partner && <Button variant="primary" disabled={save.isPending || slug === (data?.slug ?? "")}>Save link</Button>}
          <p className="text-xs text-muted">Give this link to your clients. The page carries your name, logo and colour; each client signs in with the login you create for them on their client page. To use an address of your own instead, see Your own web address below.</p>
        </form>
      </Card>
    </div>
  );
}
