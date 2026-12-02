import type { Metadata } from "next";
import { ENTITY, GRIEVANCE_OFFICER, HOSTING, PRODUCT, SUBPROCESSORS } from "@/lib/legal";
import { LegalDocument, type Section } from "../legal-document";

export const metadata: Metadata = {
  title: "Privacy Policy",
  description: `How ${ENTITY.legalName} handles the personal data of firms that use ${PRODUCT}, their staff, and visitors to this site.`,
};

const sections: Section[] = [
  {
    id: "who",
    heading: "Who we are and what this covers",
    body: [
      `${ENTITY.legalName} ("we") runs ${PRODUCT}. This policy explains how we handle personal data for which we decide the purpose, as the Data Fiduciary under the Digital Personal Data Protection Act, 2023 (DPDP Act) and the DPDP Rules, 2025:`,
      {
        list: [
          "people at firms that use or ask about the service (owners, partners and staff);",
          "visitors to this website;",
          "anyone who writes to us.",
        ],
      },
      {
        note: "Investors' data is different. When a distributor loads its clients' portfolios, the distributor decides why and how that data is used, so the distributor is the Data Fiduciary and we only process it for them. Each distributor has its own privacy notice for its clients, which it gives them when it asks for their consent; ask your distributor for it if you do not have it. Our duties to distributors are in the [Data Processing Agreement](/dpa).",
      },
    ],
  },
  {
    id: "collect",
    heading: "What we collect",
    body: [
      {
        table: {
          head: ["Data", "Where it comes from"],
          rows: [
            ["Name, work email, phone and role of each office login", "You, when you sign up or add a colleague"],
            ["Firm name, address, ARN details, GSTIN and billing contact", "You, when you sign up or update Settings"],
            ["Payment status and the last digits of the card or the UPI ID used", "Razorpay, our payment partner. We never see full card numbers"],
            ["Sign-in records: time, IP address, browser, two-step sign-in status", "Your device, when you sign in"],
            ["Messages and support requests", "You, when you write to us"],
            ["Basic technical data about errors and page loads", "Your browser, while you use the service"],
          ],
        },
      },
      "We do not collect sensitive data about firm staff beyond what is listed, and we do not buy data about you from others.",
    ],
  },
  {
    id: "why",
    heading: "Why we use it",
    body: [
      {
        list: [
          "to create and run your firm's account and let your team sign in safely;",
          "to bill you, issue GST invoices and keep accounting records the law requires;",
          "to answer support requests and tell you about changes to the service, security issues or your plan;",
          "to keep the service secure, detect misuse and fix faults;",
          "to send occasional product news, only if you agree, with a one-click way to stop.",
        ],
      },
      "We rely on your consent, given when you sign up, and on the legitimate uses the DPDP Act allows, such as meeting a legal obligation. Where we rely on consent you can withdraw it at any time, as easily as you gave it; withdrawing does not affect anything done before.",
    ],
  },
  {
    id: "share",
    heading: "Who we share it with",
    body: [
      "We do not sell personal data or share it for advertising. We share it only with service providers who process it for us under contract, and with authorities when the law requires.",
      {
        table: {
          head: ["Provider", "What for", "Where"],
          rows: SUBPROCESSORS.map((s) => [s.name, s.purpose, s.location]),
        },
      },
    ],
  },
  {
    id: "where",
    heading: "Where it is kept",
    body: [
      `The service and its database are hosted with ${HOSTING.provider} in ${HOSTING.region}, ${HOSTING.country}. If a provider we use processes any data outside India, we will make sure it is not in a country the Government of India restricts, and list it here.`,
    ],
  },
  {
    id: "retention",
    heading: "How long we keep it",
    body: [
      {
        list: [
          "Account data: while your firm's subscription lasts, then for the export period described in the [Terms](/terms), then deleted.",
          "Invoices and payment records: eight years, as tax and company law require.",
          "Sign-in and security logs: one year, kept in India (CERT-In asks for at least 180 days), then deleted.",
          "Support messages: two years after the conversation ends.",
        ],
      },
    ],
  },
  {
    id: "security",
    heading: "How we protect it",
    body: [
      "Data is encrypted in transit and at rest, passwords are stored only as Argon2 hashes, and access by our staff is limited and logged. The [Security page](/security) describes the measures in full.",
      "If a breach affects your personal data we will tell you without delay, and tell the Data Protection Board of India as the law requires.",
    ],
  },
  {
    id: "cookies",
    heading: "Cookies and similar storage",
    body: [
      "We use one essential cookie to keep you signed in, and your browser's local storage to remember choices such as light or dark theme. We do not use advertising cookies or third-party trackers on the service.",
    ],
  },
  {
    id: "rights",
    heading: "Your rights",
    body: [
      "Under the DPDP Act you can ask us to:",
      {
        list: [
          "tell you what personal data we hold about you and how we use it;",
          "correct, complete or update it;",
          "erase it, unless we must keep it by law;",
          "nominate someone to exercise your rights if you die or cannot act;",
          "hear and resolve a grievance about how we handle it.",
        ],
      },
      `Write to ${ENTITY.supportEmail} or to the Grievance Officer below. We will confirm who you are before acting, and answer within the time the law sets. If you are not satisfied with our answer, you may complain to the Data Protection Board of India.`,
    ],
  },
  {
    id: "children",
    heading: "Children",
    body: [
      "Office logins are for adults acting for a business. We do not knowingly collect personal data from children for our own purposes. A distributor that holds a minor's portfolio is responsible for obtaining a parent or guardian's consent.",
    ],
  },
  {
    id: "changes",
    heading: "Changes to this policy",
    body: [
      "We will post any change here with a new date, and email firm owners about important changes before they take effect.",
    ],
  },
  {
    id: "grievance",
    heading: "Grievance Officer",
    body: [
      `${GRIEVANCE_OFFICER.name}, ${GRIEVANCE_OFFICER.designation}, ${ENTITY.legalName}, ${GRIEVANCE_OFFICER.address}. Email ${GRIEVANCE_OFFICER.email}, phone ${GRIEVANCE_OFFICER.phone}. More on the [Grievance Officer page](/grievance).`,
    ],
  },
];

export default function Privacy() {
  return (
    <LegalDocument
      title="Privacy Policy"
      summary={`How we handle the personal data of the firms that use ${PRODUCT}, their staff, and visitors to this site. Investors whose distributor uses ${PRODUCT} should read their distributor's own privacy notice.`}
      appliesTo="Firms, their staff, and site visitors"
      sections={sections}
    />
  );
}
