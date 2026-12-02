import type { Metadata } from "next";
import { ENTITY, PRODUCT, TRIAL_DAYS } from "@/lib/legal";
import { LegalDocument, type Section } from "../legal-document";

export const metadata: Metadata = {
  title: "Shipping and Delivery",
  description: `${PRODUCT} is delivered online. Nothing is shipped; access starts when a payment succeeds.`,
};

const sections: Section[] = [
  {
    id: "what",
    heading: "What is delivered",
    body: [
      `${PRODUCT} is software used in a web browser. A subscription gives your firm access to it online. No physical goods are sold, and nothing is shipped or posted to you.`,
    ],
  },
  {
    id: "when",
    heading: "When access starts",
    body: [
      {
        list: [
          `The ${TRIAL_DAYS}-day free trial starts as soon as you sign up.`,
          "A paid plan starts as soon as the payment succeeds. The new plan shows in Settings straight away, and the invoice is emailed to the firm owner.",
          "If a payment has gone through but your plan has not changed within one hour, write to us and we will put it right the same working day.",
        ],
      },
    ],
  },
  {
    id: "where",
    heading: "Where it is available",
    body: [
      `${PRODUCT} is sold to businesses in India and priced in Indian rupees. It can be used from anywhere with an internet connection; your firm's data stays in India, as the [Security](/security) page explains.`,
    ],
  },
  {
    id: "problems",
    heading: "If something goes wrong",
    body: [
      `If you cannot reach the service, check the [system status](/status) page, then write to ${ENTITY.supportEmail} or call ${ENTITY.phone}. Refunds for payments taken by mistake are covered by [Refunds and Cancellation](/refunds).`,
    ],
  },
];

export default function Delivery() {
  return (
    <LegalDocument
      title="Shipping and Delivery"
      summary={`${PRODUCT} is a service delivered online. Nothing is shipped, and access starts as soon as a payment succeeds.`}
      appliesTo="Free trials and paid subscriptions"
      sections={sections}
    />
  );
}
