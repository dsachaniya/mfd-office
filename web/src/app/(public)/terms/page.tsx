import type { Metadata } from "next";
import { ENTITY, GRIEVANCE_OFFICER, GST_RATE, HOSTING, PRODUCT, TRIAL_DAYS } from "@/lib/legal";
import { LegalDocument, type Section } from "../legal-document";

export const metadata: Metadata = {
  title: "Terms of Service",
  description: `The agreement between a mutual fund distributor's firm and ${ENTITY.legalName} for the use of ${PRODUCT}.`,
};

const sections: Section[] = [
  {
    id: "about",
    heading: "About these terms",
    body: [
      `These terms are an agreement between ${ENTITY.legalName}, a ${ENTITY.kind} registered in India (${ENTITY.cin}), with its registered office at ${ENTITY.address} ("we", "us"), and the business that signs up for ${PRODUCT} ("you", "the firm").`,
      `${PRODUCT} is sold to businesses only. By signing up you confirm that you act for a business, that you are authorised to accept these terms for it, and that the firm or its people hold a valid ARN from the Association of Mutual Funds in India (AMFI) for the work you use ${PRODUCT} for.`,
      "These terms, the [Data Processing Agreement](/dpa), the [Refunds and Cancellation policy](/refunds) and the plan you choose make up the whole agreement. If they conflict, the Data Processing Agreement wins on personal data, then these terms.",
    ],
  },
  {
    id: "service",
    heading: "What the service is, and is not",
    body: [
      `${PRODUCT} is software that reads the firm's registrar (RTA) files, its clients' consolidated account statements (CAS) and details entered by hand, and shows portfolios, reports and business figures to the firm and to the investors it invites.`,
      {
        list: [
          `It does not place, route or confirm orders. Nothing is bought, sold, switched or redeemed through ${PRODUCT}.`,
          "It does not hold, receive or move money or units for anyone.",
          "It is not a mutual fund distributor, an investment adviser, a stock broker, a stock exchange platform or a payment aggregator, and we are not registered as any of these.",
          "It does not give investment advice. Calculators, goal projections and research figures are tools, not recommendations.",
        ],
      },
    ],
  },
  {
    id: "accounts",
    heading: "Your account and your users",
    body: [
      "You choose who in your office gets a login, and you create the investor logins for your clients. You are responsible for everything done under your firm's logins, for removing access when someone leaves, and for keeping passwords and two-step sign-in codes private.",
      "Tell us at once at " + ENTITY.securityEmail + " if you think a login has been misused. We may lock a login we believe is compromised and will tell you when we do.",
    ],
  },
  {
    id: "data",
    heading: "Your data and your clients' data",
    body: [
      "Your data stays yours. You own the client records, files and documents you put into the service, and you can export them at any time.",
      "For your clients' personal data you are the Data Fiduciary under the Digital Personal Data Protection Act, 2023, and we process it only on your instructions as your Data Processor. The [Data Processing Agreement](/dpa) sets out how, and forms part of these terms.",
      "You are responsible for having a lawful basis, such as your clients' consent, for loading their data, and for giving them a privacy notice. We provide a notice you can use, at /p/<your-name>/privacy on this site; send that link to your clients when you ask for their consent.",
      `We keep each firm's data apart from every other firm's. We do not use your clients' data for our own marketing or analytics, or share it across firms, consistent with the confidentiality the AMFI Code of Conduct asks of distributors. Your data is stored in ${HOSTING.country} (${HOSTING.region}).`,
    ],
  },
  {
    id: "accuracy",
    heading: "Accuracy of information",
    body: [
      "What the service shows can only be as accurate as what it is given: the RTA files you load, the CAS statements your clients import, NAVs published by AMFI and details typed in by you or your clients. We do not check them against the fund houses' records.",
      "Portfolio values, returns, gains and tax figures are estimates for information. They are not a statement of account, a contract note or a tax computation, and the fund house or registrar's records are final. Check anything important with them before relying on it.",
    ],
  },
  {
    id: "regulation",
    heading: "Your regulatory duties",
    body: [
      "You remain responsible for your own obligations as a distributor: the AMFI Code of Conduct, SEBI circulars that apply to distributors, disclosing the commission you receive, and the suitability of anything you suggest to a client.",
      "Anything you send to clients through the service (reports, messages, campaigns) is sent in your name and is your responsibility. It must not present you as an investment adviser unless you are registered as one.",
    ],
  },
  {
    id: "use",
    heading: "Acceptable use",
    body: [
      "You agree not to:",
      {
        list: [
          "load data you are not entitled to hold, or data about people who are not your clients;",
          "share logins, or resell or give access to the service to another business;",
          "copy, scrape or reverse-engineer the service, or try to reach another firm's data;",
          "test the service's security without our written permission (see the [Security page](/security) for how to report a problem);",
          "use the service to send unsolicited messages, or for anything unlawful.",
        ],
      },
    ],
  },
  {
    id: "fees",
    heading: "Plans, fees and payment",
    body: [
      `Plans are priced by the number of clients in your office, as shown on the [Pricing page](/pricing) when you subscribe. Prices exclude GST, charged at ${GST_RATE}% or the rate in force. You get a GST invoice for each payment from ${ENTITY.legalName} (GSTIN ${ENTITY.gstin}).`,
      "Fees are billed monthly in advance through our payment partner, Razorpay, and renew automatically until you cancel. If your client count grows past your plan, we will ask you to move to the plan that fits; we will not block your existing clients without notice.",
      "We may change prices with at least 30 days' notice by email. A change applies from your next billing date after the notice ends.",
    ],
  },
  {
    id: "trial",
    heading: "Free trial",
    body: [
      `A new firm gets a ${TRIAL_DAYS}-day free trial without a card. At the end of the trial the office becomes read-only until you choose a plan. Data from a trial that does not convert is deleted 30 days after the trial ends, unless you ask us to delete it sooner.`,
    ],
  },
  {
    id: "suspension",
    heading: "Non-payment and suspension",
    body: [
      "If a payment fails we will tell you and retry. If it is still unpaid [7] days after the due date, the office becomes read-only: you and your clients can still sign in, view and export, but cannot add or change anything.",
      "If it is still unpaid [30] days after the due date, we may suspend the account. A suspended firm can still ask us for an export of its data for a further [30] days. Paying what is due restores the account.",
      "We may also suspend access at once, with notice as soon as we can give it, if it is needed to stop a security threat, comply with law, or stop a serious breach of these terms.",
    ],
  },
  {
    id: "ending",
    heading: "Cancellation and ending the agreement",
    body: [
      "You can cancel at any time from Settings. Cancellation takes effect at the end of the period you have paid for; the [Refunds and Cancellation policy](/refunds) explains refunds.",
      "Either side may end the agreement if the other seriously breaches it and does not put it right within 30 days of being told.",
      "After the agreement ends, your office stays read-only for [30] days so you can export your data. We then delete it from the live service; copies in backups are deleted as those backups expire, within [35] further days.",
    ],
  },
  {
    id: "availability",
    heading: "Availability and support",
    body: [
      "We aim to keep the service available 99.5% of each month, excluding planned maintenance announced in advance. This is a target, not a guarantee, and no service credits apply.",
      `Support is by email at ${ENTITY.supportEmail} on working days.`,
    ],
  },
  {
    id: "ip",
    heading: "Intellectual property",
    body: [
      `We own ${PRODUCT}, its software and its design. You get a non-exclusive, non-transferable right to use it for your firm during the agreement. Your logo, name and content remain yours, and you allow us to show them to your users as part of the service.`,
      "If you send us ideas or feedback, we may use them without obligation to you.",
    ],
  },
  {
    id: "confidentiality",
    heading: "Confidentiality",
    body: [
      "Each side will keep the other's confidential information private and use it only for this agreement, except where the law requires disclosure. This lasts for three years after the agreement ends, and for as long as the information remains personal data.",
    ],
  },
  {
    id: "warranties",
    heading: "Warranties",
    body: [
      "We will provide the service with reasonable skill and care. Apart from that, and to the extent the law allows, the service is provided as it is, without other promises, including that it will be free of errors or suit a particular purpose.",
    ],
  },
  {
    id: "liability",
    heading: "Limitation of liability",
    body: [
      "Our total liability to you for all claims under or in connection with this agreement, in any year, is limited to the fees you paid us in the 12 months before the event that gave rise to the claim.",
      "Neither side is liable for indirect or consequential loss, loss of profit, revenue, business or goodwill. We are not liable for investment decisions made by you or your clients, or for losses that come from inaccurate data supplied by registrars, fund houses, AMFI, your clients or you.",
      "Nothing in these terms limits liability for fraud, or anything else the law does not allow to be limited.",
    ],
  },
  {
    id: "indemnity",
    heading: "Indemnity",
    body: [
      "You will make good our reasonable losses from a claim by a third party (including your clients or a regulator) that arises from data you loaded without the right to, from messages you sent through the service, or from your breach of the law or of these terms.",
    ],
  },
  {
    id: "changes",
    heading: "Changes to these terms",
    body: [
      "We may update these terms. We will email the firm's main contact at least 30 days before a change that reduces your rights takes effect. If you do not agree, you may cancel before then and get a pro-rata refund of any period paid in advance.",
    ],
  },
  {
    id: "law",
    heading: "Governing law and disputes",
    body: [
      `These terms are governed by the laws of India. Both sides will first try to settle a dispute by talking in good faith for 30 days. If that fails, it will be settled by arbitration under the Arbitration and Conciliation Act, 1996, by a sole arbitrator appointed by agreement, seated in ${ENTITY.city} and held in English. Subject to that, the courts at ${ENTITY.city} have exclusive jurisdiction.`,
    ],
  },
  {
    id: "contact",
    heading: "Contact",
    body: [
      `${ENTITY.legalName}, ${ENTITY.address}. Email ${ENTITY.supportEmail}.`,
      `Complaints go to our Grievance Officer, ${GRIEVANCE_OFFICER.name}, at ${GRIEVANCE_OFFICER.email}. See the [Grievance Officer page](/grievance).`,
    ],
  },
];

export default function Terms() {
  return (
    <LegalDocument
      title="Terms of Service"
      summary={`The agreement between a mutual fund distributor's firm and us for the use of ${PRODUCT}. It is a business-to-business agreement: investors who sign in through a firm's link are covered by that firm's own terms and privacy notice.`}
      appliesTo="Firms that subscribe, and their staff"
      sections={sections}
    />
  );
}
