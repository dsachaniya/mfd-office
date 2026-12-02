import type { Metadata } from "next";
import { ENTITY, HOSTING, PRODUCT } from "@/lib/legal";
import { LegalDocument, type Section } from "../legal-document";

export const metadata: Metadata = {
  title: "Security",
  description: `Where ${PRODUCT} keeps data, how it is encrypted, backed up and protected.`,
};

const sections: Section[] = [
  {
    id: "hosting",
    heading: "Hosting region",
    body: [
      `${PRODUCT} runs on ${HOSTING.provider} in ${HOSTING.region}. The database, uploaded files and backups all stay in ${HOSTING.country}.`,
      "The data centres are run by AWS, which holds ISO 27001 and SOC 2 certifications for them; physical security is theirs.",
    ],
  },
  {
    id: "encryption",
    heading: "Encryption",
    body: [
      {
        list: [
          "In transit: every connection uses HTTPS (TLS 1.2 or later), and browsers are told never to connect without it (HSTS).",
          "At rest: the database, file storage and backups are encrypted with AES-256 keys held in AWS Key Management Service.",
          "Secrets inside the data, such as the passwords that open registrar files and two-step sign-in keys, are encrypted again by the application with keys kept apart from the database, so a copy of the database alone does not reveal them.",
          "Passwords are never stored. We keep only an Argon2 hash, which cannot be turned back into the password.",
        ],
      },
    ],
  },
  {
    id: "isolation",
    heading: "Each firm's data kept apart",
    body: [
      "Every record belongs to one firm, and every request is limited to the firm of the person signed in. An investor sees only their own and their family's records, as their distributor set up. Automated tests check this on every change.",
    ],
  },
  {
    id: "access",
    heading: "Signing in and access",
    body: [
      {
        list: [
          "Two-step sign-in with an authenticator app for office logins, required for the platform's own administrators.",
          "Sign-in attempts are rate-limited, and sessions can be signed out everywhere at once.",
          "Our staff reach a firm's data only to provide support, and that access is recorded in the firm's own audit log.",
          "Important actions (sign-ins, exports, changes to logins and permissions, deletions) are written to an append-only audit log kept for at least one year.",
        ],
      },
    ],
  },
  {
    id: "backups",
    heading: "Backups and recovery",
    body: [
      {
        list: [
          "The managed database keeps point-in-time recovery for [7] days.",
          "A full backup is taken every night, encrypted, and kept in a separate storage account in India for [35] days.",
          "We restore a backup into a separate environment every quarter to check it works.",
          "Recovery targets: data loss of at most [15 minutes] (RPO), and the service back within [4 hours] (RTO) after a major failure.",
        ],
      },
    ],
  },
  {
    id: "application",
    heading: "Application security",
    body: [
      {
        list: [
          "Browser protections: a content security policy, no framing by other sites, and cookies marked Secure, HttpOnly and SameSite.",
          "Dependencies are scanned for known vulnerabilities, and updates are applied regularly.",
          "Errors and unusual activity are monitored, and alerts reach the team on call.",
          "An independent penetration test by a CERT-In empanelled auditor is planned before general availability, and yearly after.",
        ],
      },
      `${PRODUCT} never handles investment transactions or investor money, which removes a whole class of fraud risk.`,
    ],
  },
  {
    id: "incidents",
    heading: "If something goes wrong",
    body: [
      "We keep a written incident response plan. If a personal data breach affects a firm, we tell the firm without delay so it can inform its clients and the Data Protection Board of India, and we report incidents to CERT-In within six hours where the rules require. The [Data Processing Agreement](/dpa) sets out these commitments.",
    ],
  },
  {
    id: "report",
    heading: "Reporting a security problem",
    body: [
      `If you find a vulnerability, write to ${ENTITY.securityEmail} with the details and how to reproduce it. Please do not access other people's data, disrupt the service, or make the problem public before we have fixed it. We will acknowledge your report within two working days and keep you updated.`,
    ],
  },
];

export default function Security() {
  return (
    <LegalDocument
      title="Security"
      summary={`How ${PRODUCT} protects the data distributors and their clients trust it with: where it is kept, how it is encrypted, who can reach it, and how it is backed up.`}
      appliesTo="The whole service"
      sections={sections}
    />
  );
}
