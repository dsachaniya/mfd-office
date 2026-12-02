"use client";

import { useState } from "react";
import { Button, Card, ErrorNote, Field, Input, Loading, PageHeader } from "@/components/ui";
import { type Firm, PartnerOnly, Saved, useFirm, useIsPartner, useSaveFirm } from "../shared";
import { CustomDomain } from "./custom-domain";
import { WhiteLabel } from "./white-label";

const SWATCHES = ["#0f766e", "#1d4ed8", "#4338ca", "#7c3aed", "#be185d", "#b91c1c", "#c2410c", "#a16207", "#15803d", "#334155"];
const HEX = /^#[0-9a-fA-F]{6}$/;

/** Dark colours carry white text well; a pale one would make the buttons unreadable. */
function tooPale(hex: string) {
  const [r, g, b] = [1, 3, 5].map((i) => parseInt(hex.slice(i, i + 2), 16) / 255).map((c) => (c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4));
  return 1.05 / (0.2126 * r + 0.7152 * g + 0.0722 * b + 0.05) < 3;
}

function BrandingForm({ firm }: { firm: Firm }) {
  const partner = useIsPartner();
  const save = useSaveFirm();
  const [colour, setColour] = useState(firm.brand_color);
  const valid = HEX.test(colour);
  const shown = valid ? colour : firm.brand_color;
  const changed = colour.toLowerCase() !== firm.brand_color.toLowerCase();
  const pick = (c: string) => {
    save.reset();
    setColour(c);
  };

  return (
    <div className="grid gap-5 lg:grid-cols-2">
      <Card title="Brand colour">
        <form
          className="space-y-4"
          onSubmit={(e) => {
            e.preventDefault();
            save.mutate({ brand_color: colour });
          }}
        >
          <ErrorNote error={save.error} />
          <fieldset disabled={!partner} className="space-y-4">
            <div className="flex flex-wrap gap-2">
              {SWATCHES.map((c) => (
                <button
                  key={c}
                  type="button"
                  aria-label={`Use ${c}`}
                  onClick={() => pick(c)}
                  className={`h-8 w-8 rounded-full border-2 ${colour.toLowerCase() === c ? "border-ink" : "border-white"} shadow ring-1 ring-line`}
                  style={{ background: c }}
                />
              ))}
            </div>
            <div className="flex items-end gap-3">
              <Field label="Pick any colour">
                <input type="color" aria-label="Colour picker" value={shown} onChange={(e) => pick(e.target.value)} className="h-9 w-16 cursor-pointer rounded-lg border border-line bg-surface p-1" />
              </Field>
              <Field label="Hex code" error={valid ? undefined : "Use a hex colour like #0f766e"} className="w-44">
                <Input value={colour} onChange={(e) => pick(e.target.value.trim())} maxLength={7} spellCheck={false} />
              </Field>
            </div>
            {valid && tooPale(colour) && <p className="text-xs text-amber-700 dark:text-amber-300">This colour is pale: white text on buttons will be hard to read. A darker shade works better.</p>}
          </fieldset>
          {partner && (
            <div className="flex items-center justify-end gap-3">
              <Saved show={save.isSuccess && !changed} />
              <Button type="button" onClick={() => pick(firm.brand_color)} disabled={!changed}>Reset</Button>
              <Button variant="primary" type="submit" disabled={save.isPending || !changed || !valid}>Save colour</Button>
            </div>
          )}
          <p className="text-xs text-muted">Name, tagline and contact details are on the Firm profile tab. The colour is used across the office, the investor portal and branded material.</p>
        </form>
      </Card>

      <Card title="Preview">
        {/* --brand is overridden for this box only, so every brand-coloured class inside shows the colour being tried */}
        <div style={{ "--brand": shown } as React.CSSProperties} className="overflow-hidden rounded-xl border border-line">
          <div className="flex">
            <div className="w-40 shrink-0 border-r border-line bg-surface p-3">
              <div className="truncate font-semibold text-brand">{firm.name}</div>
              {firm.tagline && <div className="truncate text-xs text-muted">{firm.tagline}</div>}
              <div className="mt-3 space-y-1 text-sm">
                <div className="rounded-lg bg-brand/10 px-2 py-1.5 font-medium text-brand">Dashboard</div>
                <div className="px-2 py-1.5 text-ink/70">Clients</div>
                <div className="px-2 py-1.5 text-ink/70">Reports</div>
              </div>
            </div>
            <div className="flex-1 space-y-3 bg-canvas p-4">
              <div className="flex gap-2">
                <span className="inline-flex h-9 items-center rounded-lg bg-brand px-3.5 text-sm font-medium text-white">Primary button</span>
                <span className="inline-flex h-9 items-center border-b-2 border-brand px-2 text-sm font-medium text-brand">Active tab</span>
              </div>
              <div className="overflow-hidden rounded-lg border border-line bg-white">
                <div className="bg-brand px-4 py-3 text-white">
                  <div className="font-semibold">{firm.name}</div>
                  {firm.tagline && <div className="text-xs opacity-90">{firm.tagline}</div>}
                </div>
                <div className="px-4 py-3 text-xs text-muted">
                  Branded material and client reports carry this header.
                  <div className="mt-1 text-ink/80">{[firm.phone, firm.contact_email].filter(Boolean).join(" · ")}</div>
                </div>
              </div>
            </div>
          </div>
        </div>
      </Card>
    </div>
  );
}

export default function BrandingPage() {
  const partner = useIsPartner();
  const { data, error, isLoading } = useFirm();
  if (isLoading) return <Loading />;
  if (error || !data) return <ErrorNote error={error ?? "No data"} />;
  return (
    <>
      <PageHeader title="Branding" hint="Your colour, logo and web address on every screen, report and message." />
      {!partner && <PartnerOnly />}
      <BrandingForm firm={data} />
      <WhiteLabel />
      <CustomDomain partner={partner} />
    </>
  );
}
