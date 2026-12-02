"use client";

import { useQuery } from "@tanstack/react-query";
import { ArrowLeft } from "lucide-react";
import Link from "next/link";
import { useParams } from "next/navigation";
import { LegalDocument, literal, type Section } from "@/app/(public)/legal-document";
import type { Brand } from "@/components/sign-in";
import { Empty, Loading } from "@/components/ui";
import { api } from "@/lib/api";
import { DISCLAIMERS, ENTITY, GRIEVANCE_OFFICER, HOSTING, PRODUCT, firmDisclaimer } from "@/lib/legal";

/** What /public/brand/<slug> sends; address and ARN only once the API includes them. */
type FirmNotice = Brand & { address?: string | null };

const OWN_BRAND = "[--brand:var(--brand-base)] dark:[--brand:color-mix(in_oklab,var(--brand-base)_78%,white)]";

/** The firm's contact lines, each value escaped: the firm sets these freely, so they must never read as page markup. */
function contactLines(firm: FirmNotice): string[] {
  const lines = [
    firm.contact_email ? `Email: ${literal(firm.contact_email)}` : null,
    firm.phone ? `Phone: ${literal(firm.phone)}` : null,
    firm.address ? `Address: ${literal(firm.address)}` : null,
  ].filter((l): l is string => !!l);
  return lines.length ? lines : ["Contact details: ask your relationship manager at the firm."];
}

function noticeSections(firm: FirmNotice): Section[] {
  // the firm's own values, escaped once here; everything else in these sections is the page's own text
  const name = literal(firm.name);
  const arn = firm.arn ? literal(firm.arn) : null;
  const contact = contactLines(firm);
  return [
    {
      id: "who",
      heading: "Who is responsible for your data",
      body: [
        `${name} is your mutual fund distributor. ${name} decides why and how your personal data is used here, so it is the Data Fiduciary for your data under the Digital Personal Data Protection Act, 2023.`,
        { list: contact },
        `The app is provided by ${ENTITY.legalName} under the name ${PRODUCT}. It runs the software for ${name} as a Data Processor: it handles your data only as ${name} instructs, under a written agreement, and never for its own purposes.`,
      ],
    },
    {
      id: "data",
      heading: "What data is used",
      body: [
        {
          list: [
            "who you are: name, PAN, date of birth, and the family members, joint holders and nominees on your folios;",
            "how to reach you: email address, mobile number and address;",
            "your mutual fund folios, holdings and transactions, from the registrar files (CAMS, KFintech) that fund houses send your distributor;",
            "anything you add yourself: a CAS statement, funds held elsewhere, shares, deposits, gold, property, loans and goals;",
            "sign-in records: when you signed in, from which device and IP address.",
          ],
        },
      ],
    },
    {
      id: "why",
      heading: "Why it is used",
      body: [
        {
          list: [
            "to show you your investments, their value, gains and returns, in one place;",
            "to prepare statements and reports you ask for, such as capital gains;",
            `so ${name} can service your investments: reviews, reminders about SIPs and renewals, and messages about your portfolio;`,
            `so ${name} can meet its duties as a distributor, such as keeping records the AMFI and SEBI rules require.`,
          ],
        },
        `Your data is not sold, and it is not used to market other businesses' products to you. ${PRODUCT} does not share it with other distributors.`,
      ],
    },
    {
      id: "consent",
      heading: "Your consent, and taking it back",
      body: [
        `${name} uses your data with your consent, given when you agree to this notice, and where the law otherwise allows. You can withdraw your consent at any time by writing to ${name} at the contact above; it is as easy as giving it.`,
        `If you withdraw, ${name} will close your login and stop using your data for the purposes above. It may still keep records it must keep by law, for as long as the law requires. Withdrawing does not affect anything done before.`,
      ],
    },
    {
      id: "who-sees",
      heading: "Who can see it",
      body: [
        {
          list: [
            `staff at ${name} who look after your account;`,
            `the head of your family group, if ${name} has set one up and you have agreed to it;`,
            `${ENTITY.legalName} and the service providers it uses to run the app (hosting, email), only to run it for ${name};`,
            "authorities, when the law requires.",
          ],
        },
        "Nothing is sent to fund houses or registrars through this app. It does not place orders or move money.",
      ],
    },
    {
      id: "where",
      heading: "Where it is kept, and for how long",
      body: [
        `Your data is stored in ${HOSTING.country} (${HOSTING.provider}, ${HOSTING.region}), encrypted, with backups that also stay in India.`,
        `It is kept while you are a client of ${name}. When you stop being a client, or withdraw consent, it is deleted, except records ${name} must keep by law. Copies in backups are deleted as those backups expire.`,
      ],
    },
    {
      id: "rights",
      heading: "Your rights",
      body: [
        "You can ask to:",
        {
          list: [
            "see a summary of the personal data held about you and how it is used;",
            "correct, complete or update it;",
            "have it erased, unless it must be kept by law;",
            "nominate someone to act for you if you die or cannot act;",
            "have a complaint heard and resolved.",
          ],
        },
        `Send your request to ${name} at the contact above. They will confirm who you are and answer within the time the law sets.`,
      ],
    },
    {
      id: "complaints",
      heading: "Complaints",
      body: [
        `Write first to ${name}. If something is about the app itself, you can also write to ${ENTITY.legalName}'s Grievance Officer, ${GRIEVANCE_OFFICER.name}, at ${GRIEVANCE_OFFICER.email}.`,
        "If your complaint about personal data is not resolved, you may approach the Data Protection Board of India.",
      ],
    },
    {
      id: "advice",
      heading: "Not investment advice",
      body: [firmDisclaimer(name, arn), DISCLAIMERS.accuracy, DISCLAIMERS.amfiRisk],
    },
  ];
}

function FirmMark({ firm }: { firm: FirmNotice }) {
  if (firm.logo)
    // eslint-disable-next-line @next/next/no-img-element
    return <img src={firm.logo} alt="" className="size-9 rounded-xl bg-white object-contain p-0.5 ring-1 ring-line" />;
  return (
    <span className="flex size-9 items-center justify-center rounded-xl bg-brand-deep text-xs font-semibold text-white">
      {firm.name.split(/\s+/).map((w) => w[0]).slice(0, 2).join("").toUpperCase()}
    </span>
  );
}

/** A firm's privacy notice for its investors, at /p/<slug>/privacy: the firm is the Data Fiduciary. */
export default function FirmPrivacy() {
  const { slug } = useParams<{ slug: string }>();
  const { data: firm, isLoading, isError } = useQuery({
    queryKey: ["brand", slug],
    queryFn: () => api.get<FirmNotice>(`/public/brand/${encodeURIComponent(slug)}`),
    retry: false,
  });

  if (isLoading)
    return (
      <div className="mx-auto max-w-3xl p-4 pt-10">
        <Loading />
      </div>
    );
  if (isError || !firm)
    return (
      <div className="mx-auto max-w-md p-4 pt-16">
        <Empty>This privacy notice is not in use. Check the link your distributor sent you.</Empty>
      </div>
    );

  return (
    <div className={`flex min-h-dvh flex-col ${OWN_BRAND}`} style={{ "--brand-base": firm.brand_color } as React.CSSProperties}>
      <header className="sticky top-0 z-30 border-b border-line/70 bg-canvas/85 backdrop-blur-md">
        <div className="mx-auto flex h-14 max-w-6xl items-center gap-3 px-4 sm:h-16 sm:px-6">
          <FirmMark firm={firm} />
          <span className="min-w-0 truncate text-[15px] font-semibold tracking-tight">{firm.name}</span>
          <Link
            href={`/p/${encodeURIComponent(slug)}`}
            className="ml-auto inline-flex h-9 shrink-0 items-center gap-1.5 rounded-xl border border-line bg-surface px-3 text-sm font-medium transition-colors hover:border-brand/40 hover:bg-surface-2"
          >
            <ArrowLeft size={15} aria-hidden /> Sign in
          </Link>
        </div>
      </header>

      <main className="flex-1">
        <LegalDocument
          title={`Privacy notice from ${firm.name}`}
          summary={`How ${firm.name} uses your personal data in the app it gives you to see your investments, and the choices you have.`}
          appliesTo={`Investors who are clients of ${firm.name}`}
          sections={noticeSections(firm)}
          related={false}
        />
      </main>

      <footer className="mt-16 border-t border-line bg-surface/60 pb-[calc(var(--safe-bottom)+8px)]">
        <div className="mx-auto max-w-6xl space-y-2 px-4 py-6 text-xs leading-relaxed text-muted sm:px-6">
          <p className="font-medium text-ink">{DISCLAIMERS.amfiRisk}</p>
          <p>{firmDisclaimer(firm.name, firm.arn)}</p>
          <p>
            Runs on {PRODUCT}, provided by {ENTITY.legalName} as data processor for {firm.name}.{" "}
            <Link href="/dpa" className="underline underline-offset-2 hover:text-ink">Data Processing Agreement</Link>
            {" · "}
            <Link href="/grievance" className="underline underline-offset-2 hover:text-ink">Grievance Officer</Link>
          </p>
        </div>
      </footer>
    </div>
  );
}
