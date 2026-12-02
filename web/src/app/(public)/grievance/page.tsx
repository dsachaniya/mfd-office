import type { Metadata } from "next";
import { ENTITY, GRIEVANCE_OFFICER, PRODUCT } from "@/lib/legal";
import { LegalDocument, type Section } from "../legal-document";

export const metadata: Metadata = {
  title: "Grievance Officer",
  description: `Who to write to with a complaint about ${PRODUCT}, and how quickly we answer.`,
};

const sections: Section[] = [
  {
    id: "officer",
    heading: "Grievance Officer",
    body: [
      {
        table: {
          rows: [
            ["Name", GRIEVANCE_OFFICER.name],
            ["Designation", `${GRIEVANCE_OFFICER.designation}, ${ENTITY.legalName}`],
            ["Email", GRIEVANCE_OFFICER.email],
            ["Phone", GRIEVANCE_OFFICER.phone],
            ["Address", GRIEVANCE_OFFICER.address],
            ["Hours", GRIEVANCE_OFFICER.hours],
          ],
        },
      },
      "The Grievance Officer is named under the Information Technology Act, 2000 and its rules, and handles complaints about personal data under the Digital Personal Data Protection Act, 2023.",
    ],
  },
  {
    id: "what",
    heading: "What to write about",
    body: [
      `Anything about ${PRODUCT} itself: how we handle personal data, a security concern, billing, content you believe breaks the law, or how a complaint to our support team was dealt with.`,
      "Please include your name, how to reach you, the firm involved (if any), what happened and when, and what you would like us to do. Do not send passwords, full PAN or bank details.",
    ],
  },
  {
    id: "timelines",
    heading: "How quickly we answer",
    body: [
      {
        list: [
          `We acknowledge a complaint within ${GRIEVANCE_OFFICER.acknowledgeHours} hours, with a reference number.`,
          `We aim to resolve it within ${GRIEVANCE_OFFICER.resolveDays} days, and tell you if it needs longer and why.`,
          "Requests to see, correct or erase your personal data are answered within the time the DPDP Rules set.",
        ],
      },
    ],
  },
  {
    id: "investors",
    heading: "If you are an investor",
    body: [
      `If your distributor gave you a ${PRODUCT} login, your distributor decides how your data is used and is the first place to go. Their contact details are in the privacy notice they gave you, or ask them for a copy. If they cannot help with something about ${PRODUCT} itself, write to us and we will work with them.`,
      `Complaints about an investment itself (a transaction, a statement, a payout) belong with the fund house or its registrar, CAMS or KFintech. ${PRODUCT} does not handle transactions. If they do not resolve it, you can use SEBI's SCORES portal (scores.sebi.gov.in) or the online dispute resolution portal (smartodr.in).`,
    ],
  },
  {
    id: "escalate",
    heading: "If you are not satisfied",
    body: [
      "For a complaint about personal data that we have not resolved, you may approach the Data Protection Board of India once its process is open to the public.",
    ],
  },
];

export default function Grievance() {
  return (
    <LegalDocument
      title="Grievance Officer"
      summary="Who to write to with a complaint about the service or how we handle personal data, what to include, and how quickly we answer."
      appliesTo="Everyone"
      sections={sections}
    />
  );
}
