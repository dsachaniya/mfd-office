import type { Metadata } from "next";
import { ENTITY, GRIEVANCE_OFFICER, PRODUCT, TRIAL_DAYS } from "@/lib/legal";
import { LegalDocument, type Section } from "../legal-document";

export const metadata: Metadata = {
  title: "Refunds and Cancellation",
  description: `How billing, cancelling and refunds work for ${PRODUCT} subscriptions.`,
};

const sections: Section[] = [
  {
    id: "what",
    heading: "What you pay for",
    body: [
      `${PRODUCT} is a software subscription for mutual fund distributors, billed monthly in advance through Razorpay. Each payment covers one month of the service on the plan you chose. No goods are shipped; access starts as soon as a payment succeeds.`,
      `${PRODUCT} never collects money for investments. Payments made here are only for the software.`,
    ],
  },
  {
    id: "trial",
    heading: "Free trial",
    body: [
      `The ${TRIAL_DAYS}-day trial is free and needs no card. Nothing is charged unless you choose a plan.`,
    ],
  },
  {
    id: "cancel",
    heading: "Cancelling",
    body: [
      "You can cancel at any time from Settings → Billing, or by writing to " + ENTITY.billingEmail + " from the firm owner's email address.",
      {
        list: [
          "No further payments are taken once you cancel.",
          "You keep full access until the end of the month already paid for.",
          "After that, the office is read-only for [30] days so you can export your data, and is then deleted as the [Terms](/terms) describe.",
        ],
      },
    ],
  },
  {
    id: "refunds",
    heading: "When we refund",
    body: [
      "Because you can cancel at any time and keep access to the end of the month, we do not refund part-used months. We do refund in full:",
      {
        list: [
          "a payment taken twice for the same period;",
          "a payment taken after you cancelled;",
          "a payment taken for the wrong amount, for the difference;",
          "the unused part of a month if we end the service or change these terms in a way you do not accept.",
        ],
      },
      "If the service was unavailable for a long stretch in a month you paid for, write to us and we will consider a credit or refund case by case.",
    ],
  },
  {
    id: "changes",
    heading: "Changing plans",
    body: [
      "Moving to a larger plan takes effect at once; you pay the difference for the rest of the current month. Moving to a smaller plan takes effect from the next billing date and does not create a refund.",
    ],
  },
  {
    id: "how",
    heading: "How to ask for a refund",
    body: [
      `Email ${ENTITY.billingEmail} within 30 days of the payment, with your firm's name and the invoice number. We will reply within [3] working days.`,
      "Approved refunds go back to the card, account or UPI ID the payment came from, through Razorpay. Banks usually show them within 5 to 7 working days of approval. We cannot refund to a different account.",
      "A refund comes with a GST credit note for the original invoice.",
    ],
  },
  {
    id: "failed",
    heading: "Failed payments",
    body: [
      "If a renewal payment fails we will email you and retry. If it is still unpaid, your office becomes read-only and later may be suspended, as the [Terms](/terms) explain. Nothing is lost while you sort it out, and paying restores everything.",
    ],
  },
  {
    id: "contact",
    heading: "Contact",
    body: [
      `Billing questions: ${ENTITY.billingEmail}. If you are unhappy with how a refund was handled, write to our Grievance Officer, ${GRIEVANCE_OFFICER.name}, at ${GRIEVANCE_OFFICER.email}.`,
      `${ENTITY.legalName}, ${ENTITY.address}. GSTIN ${ENTITY.gstin}.`,
    ],
  },
];

export default function Refunds() {
  return (
    <LegalDocument
      title="Refunds and Cancellation"
      summary="How billing works, how to cancel, and when money is refunded. In short: cancel any time, keep access until the end of the month you paid for, and get a full refund for any payment taken by mistake."
      appliesTo="Paid subscriptions"
      sections={sections}
    />
  );
}
