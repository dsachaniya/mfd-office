import { Building2, Clock, Headset, Mail, Phone, ReceiptText, ShieldAlert, UserCheck } from "lucide-react";
import type { Metadata } from "next";
import Link from "next/link";
import { ENTITY, GRIEVANCE_OFFICER, PRODUCT } from "@/lib/legal";
import { DraftNotice, Rich } from "../legal-document";

export const metadata: Metadata = {
  title: "Contact us",
  description: `How to reach ${PRODUCT}: support email, phone, address and who to write to for billing, security and complaints.`,
};

/** A filled-in value becomes a link; a [placeholder] stays highlighted until it is filled. */
function Value({ value, kind }: { value: string; kind: "email" | "phone" | "text" }) {
  if (value.includes("[")) return <Rich text={value} />;
  if (kind === "email")
    return <a href={`mailto:${value}`} className="font-medium text-brand underline-offset-2 hover:underline">{value}</a>;
  if (kind === "phone")
    return <a href={`tel:${value.replace(/[^\d+]/g, "")}`} className="font-medium text-brand underline-offset-2 hover:underline">{value}</a>;
  return <>{value}</>;
}

const CHANNELS = [
  { icon: Headset, title: "Help using the app", text: "Questions, problems signing in, importing files or reports.", value: ENTITY.supportEmail, kind: "email" as const },
  { icon: ReceiptText, title: "Billing", text: "Invoices, GST, plan changes, cancelling and refunds.", value: ENTITY.billingEmail, kind: "email" as const },
  { icon: ShieldAlert, title: "Security", text: "A weakness you have found, or a suspected breach.", value: ENTITY.securityEmail, kind: "email" as const },
  { icon: UserCheck, title: "Complaints", text: `${GRIEVANCE_OFFICER.name}, Grievance Officer.`, value: GRIEVANCE_OFFICER.email, kind: "email" as const },
];

export default function Contact() {
  return (
    <div className="mx-auto max-w-4xl px-4 pt-8 sm:px-6 sm:pt-12">
      <DraftNotice />
      <header className="mt-6 animate-rise">
        <p className="text-xs font-semibold uppercase tracking-wider text-brand">Contact</p>
        <h1 className="mt-1 text-[28px] font-semibold leading-tight tracking-tight sm:text-4xl">Contact us</h1>
        <p className="mt-3 max-w-2xl text-[15px] leading-relaxed text-muted">
          Write to the address that fits and a person will answer. For anything urgent during working hours, call.
        </p>
      </header>

      <div className="mt-8 grid gap-4 sm:grid-cols-2">
        <section aria-labelledby="phone" className="rounded-2xl border border-line bg-surface p-5 shadow-card">
          <h2 id="phone" className="flex items-center gap-2 text-sm font-semibold">
            <Phone size={16} className="text-brand" aria-hidden /> Phone
          </h2>
          <p className="mt-2 text-lg"><Value value={ENTITY.phone} kind="phone" /></p>
          <p className="mt-1 flex items-center gap-1.5 text-sm text-muted">
            <Clock size={14} aria-hidden /> {ENTITY.supportHours}
          </p>
        </section>
        <section aria-labelledby="address" className="rounded-2xl border border-line bg-surface p-5 shadow-card">
          <h2 id="address" className="flex items-center gap-2 text-sm font-semibold">
            <Building2 size={16} className="text-brand" aria-hidden /> Address
          </h2>
          <p className="mt-2 text-[15px] leading-relaxed">
            <Rich text={ENTITY.legalName} />
            <br />
            <Rich text={ENTITY.operatingAddress} />
          </p>
          <p className="mt-1 text-sm text-muted">Visits by appointment only.</p>
        </section>
      </div>

      <h2 className="mt-10 text-lg font-semibold tracking-tight">Email</h2>
      <ul className="mt-3 grid gap-4 sm:grid-cols-2">
        {CHANNELS.map(({ icon: Icon, title, text, value, kind }) => (
          <li key={title} className="rounded-2xl border border-line bg-surface p-5">
            <p className="flex items-center gap-2 text-sm font-semibold">
              <Icon size={16} className="text-brand" aria-hidden /> {title}
            </p>
            <p className="mt-1 text-sm text-muted"><Rich text={text} /></p>
            <p className="mt-2 flex min-w-0 items-center gap-1.5 text-[15px]">
              <Mail size={14} className="shrink-0 text-muted" aria-hidden />
              <span className="min-w-0 break-all"><Value value={value} kind={kind} /></span>
            </p>
          </li>
        ))}
      </ul>

      <h2 className="mt-10 text-lg font-semibold tracking-tight">Company details</h2>
      <div className="mt-3 overflow-hidden rounded-xl border border-line">
        <dl className="divide-y divide-line text-sm">
          {[
            ["Company", `${ENTITY.legalName}, a ${ENTITY.kind}`],
            ["CIN", ENTITY.cin],
            ["GSTIN", ENTITY.gstin],
            ["Registered office", ENTITY.address],
            ["Operating address", ENTITY.operatingAddress],
          ].map(([label, value]) => (
            <div key={label} className="grid gap-1 px-4 py-3 sm:grid-cols-[180px_minmax(0,1fr)] sm:gap-4">
              <dt className="font-medium text-muted">{label}</dt>
              <dd><Rich text={value} /></dd>
            </div>
          ))}
        </dl>
      </div>

      <p className="mt-8 rounded-xl border border-line bg-surface-2 px-4 py-3 text-sm leading-relaxed text-ink/90">
        If you are an investor, your distributor is the first place to go for anything about your investments or your login; their contact
        details are in the privacy notice they gave you. {PRODUCT} does not place orders or hold money, so for a transaction write to the fund
        house or its registrar. More in{" "}
        <Link href="/grievance" className="font-medium text-brand underline-offset-2 hover:underline">Grievance Officer</Link>.
      </p>
    </div>
  );
}
