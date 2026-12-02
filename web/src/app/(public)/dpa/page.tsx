import type { Metadata } from "next";
import { ENTITY, GRIEVANCE_OFFICER, HOSTING, PRODUCT, SUBPROCESSORS } from "@/lib/legal";
import { LegalDocument, type Section } from "../legal-document";

export const metadata: Metadata = {
  title: "Data Processing Agreement",
  description: `How ${ENTITY.legalName} processes a distributor's client data on its behalf, under the DPDP Act 2023.`,
};

const sections: Section[] = [
  {
    id: "parties",
    heading: "Parties and how this fits",
    body: [
      `This agreement is between the firm that subscribes to ${PRODUCT} (the "Data Fiduciary") and ${ENTITY.legalName} (the "Data Processor"). It forms part of the [Terms of Service](/terms) and applies whenever we process personal data of the firm's clients for the firm.`,
      'Words such as "personal data", "Data Fiduciary", "Data Processor", "Data Principal" and "personal data breach" have the meanings in the Digital Personal Data Protection Act, 2023 (the "Act") and the Digital Personal Data Protection Rules, 2025 (the "Rules").',
    ],
  },
  {
    id: "roles",
    heading: "Roles",
    body: [
      "The firm decides why and how its clients' personal data is processed, so it is the Data Fiduciary. We process that data only to provide the service to the firm, so we are its Data Processor.",
      "The firm is responsible for giving its clients a notice, having a lawful basis (such as consent) for the data it loads, and answering its clients' requests. We help, as described below.",
    ],
  },
  {
    id: "scope",
    heading: "What we process",
    body: [
      {
        table: {
          rows: [
            ["Data Principals", "The firm's clients, their family members and nominees, and people the firm records as joint holders"],
            ["Personal data", "Names, PAN, date of birth, contact details, addresses, bank details shown in registrar files, folio numbers, holdings, transactions, goals, other assets and loans, documents uploaded"],
            ["Purpose", "Showing portfolios and reports to the firm and to the clients it invites; business reports for the firm; reminders and messages the firm sends"],
            ["Duration", "For as long as the firm subscribes, plus the export and deletion periods in section 10"],
          ],
        },
      },
    ],
  },
  {
    id: "instructions",
    heading: "Processing only on the firm's instructions",
    body: [
      "We process the data only to provide the service as the firm configures it and as these terms describe, and for no purpose of our own. We do not sell it, use it for advertising, train models on it, or combine it with another firm's data.",
      "If the law requires us to process it otherwise, we will tell the firm first unless the law forbids it.",
    ],
  },
  {
    id: "people",
    heading: "Our people",
    body: [
      "Only staff who need access to run or support the service can reach the firm's data, under a duty of confidentiality. Support access to a firm's office is logged, and the firm can see it in its audit log.",
    ],
  },
  {
    id: "security",
    heading: "Security measures",
    body: [
      "We keep reasonable security safeguards in place, as section 8(5) of the Act and the Rules require, including:",
      {
        list: [
          "encryption in transit (TLS) and at rest, with secrets such as registrar file passwords encrypted separately;",
          "each firm's data kept apart, with every request limited to the signed-in firm;",
          "passwords stored only as Argon2 hashes, and two-step sign-in for office logins;",
          "access control, monitoring and logs of access kept for at least one year;",
          "daily encrypted backups, kept in India, with regular restore tests;",
          "a plan for detecting and responding to incidents.",
        ],
      },
      "The [Security page](/security) describes these measures in more detail. We may improve them over time but will not reduce the overall level of protection.",
    ],
  },
  {
    id: "subprocessors",
    heading: "Sub-processors",
    body: [
      "The firm agrees that we may use the following sub-processors. Each is bound by written terms that protect the data at least as well as this agreement, and we remain responsible to the firm for them.",
      {
        table: {
          head: ["Sub-processor", "What for", "Where"],
          rows: SUBPROCESSORS.map((s) => [s.name, s.purpose, s.location]),
        },
      },
      "We will email the firm at least 30 days before adding or replacing a sub-processor that handles client data. If the firm objects on reasonable data-protection grounds and we cannot address the concern, the firm may cancel and receive a pro-rata refund.",
    ],
  },
  {
    id: "breach",
    heading: "Personal data breaches",
    body: [
      "If we become aware of a personal data breach affecting the firm's data, we will tell the firm without delay and in any case within [24] hours, with what we know: what happened, when, the data and people likely affected, the likely consequences and what we are doing about it. We will update the firm as we learn more.",
      "This lets the firm meet its duty to inform each affected client and the Data Protection Board of India without delay, and to send the Board a detailed report within 72 hours. We will help prepare these. Where an incident must be reported to CERT-In, we will report it within six hours for the systems we run.",
    ],
  },
  {
    id: "assistance",
    heading: "Helping with clients' rights",
    body: [
      "The service lets the firm view, correct, export and delete a client's data itself. If a client contacts us directly, we will pass the request to the firm without delay and not answer it ourselves unless the firm asks. Where the firm needs more help to answer a request within the time the law sets, we will give it at no extra charge.",
    ],
  },
  {
    id: "deletion",
    heading: "Deletion and return at the end",
    body: [
      "During the agreement the firm can export its clients, folios, transactions and documents at any time.",
      "When the agreement ends, the office stays read-only for [30] days for export. We then delete the firm's data from the live service, and it leaves our backups as they expire, within [35] further days. On request we will confirm the deletion in writing.",
      "When a firm deletes an individual client, that client's data leaves the live service at once and the backups within the same backup period.",
    ],
  },
  {
    id: "location",
    heading: "Where the data is kept",
    body: [
      `The firm's data is stored in ${HOSTING.country}, with ${HOSTING.provider} in ${HOSTING.region}, and backups are kept in India. We will not transfer it to a country the Government of India has restricted under section 16 of the Act.`,
    ],
  },
  {
    id: "audit",
    heading: "Information and audits",
    body: [
      "We will answer a reasonable security questionnaire from the firm once a year and share a summary of our latest independent security test when we have one. The firm, or an auditor bound by confidentiality, may audit our compliance with this agreement once a year on 30 days' notice, at the firm's cost, in a way that does not expose other firms' data.",
    ],
  },
  {
    id: "liability",
    heading: "Liability",
    body: [
      "Each side's liability under this agreement is subject to the limits in the [Terms of Service](/terms), except where the law does not allow it to be limited.",
    ],
  },
  {
    id: "contact",
    heading: "Contact",
    body: [
      `Questions about this agreement: ${ENTITY.supportEmail}. Breach reports and security matters: ${ENTITY.securityEmail}. Grievances: ${GRIEVANCE_OFFICER.name}, ${GRIEVANCE_OFFICER.email}.`,
    ],
  },
];

export default function Dpa() {
  return (
    <LegalDocument
      title="Data Processing Agreement"
      summary="How we process a distributor's client data on its behalf. The distributor is the Data Fiduciary for its clients; we are its Data Processor and act only on its instructions."
      appliesTo="Every firm that subscribes"
      sections={sections}
    />
  );
}
