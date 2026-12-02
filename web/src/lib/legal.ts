/**
 * What the public website and the legal pages say about the business, in one place.
 *
 * Everything in square brackets is a placeholder to fill in before launch (the legal entity,
 * its address, phone, GSTIN and the Grievance Officer). The legal pages highlight any [bracketed] text
 * so nothing unfilled goes out unnoticed, and every legal page is marked DRAFT while
 * `LEGAL_DRAFT` is true. Have a lawyer read the pages before turning it off.
 *
 * The plans below feed the pricing page until billing exposes its own plans.
 */

export const PRODUCT = "MFD Office";

/** The public address of the site, for the sitemap and robots.txt (NEXT_PUBLIC_SITE_URL). */
export const SITE_URL = (process.env.NEXT_PUBLIC_SITE_URL || "http://localhost:3020").replace(/\/+$/, "");

/** Every legal page says DRAFT until a lawyer has read it and the placeholders are filled. */
export const LEGAL_DRAFT = true;
export const LEGAL_UPDATED = "30 November 2026";

/** Where "Start free trial" goes. */
export const SIGNUP_HREF = "/signup";
export const TRIAL_DAYS = 14;

/** The company that runs MFD Office and signs the contracts. */
export const ENTITY = {
  legalName: "[Company legal name]",
  kind: "[private limited company / LLP]",
  cin: "[CIN or LLPIN]",
  address: "[Registered office address]",
  /** where the business is run from day to day, if not the registered office (payment providers ask for it) */
  operatingAddress: "[Operating address, if different from the registered office]",
  gstin: "[GSTIN]",
  city: "[City]",
  phone: "[business phone number]",
  supportHours: "Monday to Friday, 10 am to 6 pm IST, except public holidays",
  supportEmail: "[support email address]",
  securityEmail: "[security email address]",
  billingEmail: "[billing email address]",
};

/** Named in the privacy policy, as the IT Rules and the DPDP Act ask. */
export const GRIEVANCE_OFFICER = {
  name: "[Grievance Officer name]",
  designation: "Grievance Officer",
  email: "[grievance email address]",
  phone: "[grievance phone number]",
  address: ENTITY.address,
  hours: ENTITY.supportHours,
  /** working hours to acknowledge a complaint */
  acknowledgeHours: 24,
  /** days to resolve a complaint */
  resolveDays: 15,
};

export const HOSTING = {
  provider: "Amazon Web Services (AWS)",
  region: "Asia Pacific (Mumbai), ap-south-1",
  country: "India",
};

/** Service providers that may handle personal data for us (the DPA lists them). */
export const SUBPROCESSORS = [
  { name: "Amazon Web Services India", purpose: "Hosting, database, file storage and backups", location: "Mumbai, India" },
  { name: "[Email provider]", purpose: "Sending email (reports, alerts, sign-in messages)", location: "[Region]" },
  { name: "Razorpay Software Private Limited", purpose: "Subscription payments (the firm's billing details only, never investor data)", location: "India" },
  { name: "[Error monitoring provider]", purpose: "Error reports, with personal data removed where possible", location: "[Region]" },
];

/** Disclaimers shown in the site footer, on the pricing page and on the legal pages. */
export const DISCLAIMERS = {
  /** the AMFI line, word for word */
  amfiRisk: "Mutual Fund investments are subject to market risks, read all scheme related documents carefully.",
  platform:
    `${PRODUCT} is software for mutual fund distributors. It is not an investment adviser, a mutual fund distributor, a stock broker or a ` +
    "transaction platform. It does not buy, sell or hold investments or money for anyone.",
  distributor:
    `Firms that use ${PRODUCT} are AMFI-registered mutual fund distributors, not SEBI-registered investment advisers. ` +
    "What they show or send through it is not investment advice. Distributors receive commission from fund houses on investments made through them.",
  accuracy:
    "Figures are built from registrar (RTA) files, CAS statements, details entered by hand and AMFI NAVs. They are not a statement of account; " +
    "the fund house or registrar's records are final.",
};

/** The same lines for one firm's own pages (their sign-in link, their privacy notice). */
export const firmDisclaimer = (firm: string, arn?: string | null) =>
  `${firm} is an AMFI-registered mutual fund distributor${arn ? ` (${arn})` : ""}, not a SEBI-registered investment adviser, ` +
  "and receives commission from fund houses on investments made through it. Nothing shown here is investment advice.";

// ---------------------------------------------------------------- plans

export type Plan = {
  code: string;
  name: string;
  /** rupees a month, before GST; null means priced by quote */
  monthly: number | null;
  /** the most clients the plan holds; null means no fixed limit */
  clients: number | null;
  staff: number | null;
  arns: number | null;
  blurb: string;
  features: string[];
  featured?: boolean;
};

export const GST_RATE = 18;

/** Priced by how many clients the office looks after. Monthly prices stay under ₹15,000 so the card mandate needs no extra approval each month. */
export const PLANS: Plan[] = [
  {
    code: "starter",
    name: "Starter",
    monthly: 999,
    clients: 150,
    staff: 2,
    arns: 1,
    blurb: "For a distributor starting out or moving a small book across.",
    features: ["Up to 150 clients", "2 office logins", "1 ARN", "Branded investor sign-in", "RTA and CAS import"],
  },
  {
    code: "growth",
    name: "Growth",
    monthly: 2499,
    clients: 600,
    staff: 5,
    arns: 3,
    blurb: "For a growing office with a small team.",
    features: ["Up to 600 clients", "5 office logins", "3 ARNs", "Everything in Starter", "Business dashboards and brokerage"],
    featured: true,
  },
  {
    code: "practice",
    name: "Practice",
    monthly: 4999,
    clients: 2000,
    staff: 15,
    arns: 10,
    blurb: "For an established practice with several ARNs.",
    features: ["Up to 2,000 clients", "15 office logins", "10 ARNs", "Everything in Growth", "Priority support"],
  },
  {
    code: "enterprise",
    name: "Larger offices",
    monthly: null,
    clients: null,
    staff: null,
    arns: null,
    blurb: "More than 2,000 clients, or several branches.",
    features: ["Any number of clients", "Logins and ARNs to suit", "Help moving your data across", "A named contact"],
  },
];

/** What every plan includes. */
export const PLAN_INCLUDES = [
  "Investor logins for every client, at no extra cost",
  "Your name, logo and colour on your own sign-in link",
  "Registrar (CAMS, KFintech) file import and CAS statement import",
  "Funds held elsewhere, other assets and loans, in one view",
  "Portfolio, capital gains and family reports",
  "Goals, calculators and client engagement tools",
  "Data kept in India, encrypted, with daily backups",
  "Export all your data at any time",
];

export const PRICING_FAQ = [
  {
    q: "What counts as a client?",
    a: "Each investor in your office: a person or a company you hold records for. Family members are separate clients, so a family of four counts as four.",
  },
  {
    q: "Do I need a card for the trial?",
    a: `No. The trial lasts ${TRIAL_DAYS} days with everything switched on. Choose a plan before it ends to keep going; if you do not, the office becomes read-only and you can still export your data.`,
  },
  {
    q: "Can I change plans later?",
    a: "Yes. Moving up takes effect at once; moving down takes effect from your next billing date, once your client count fits the smaller plan.",
  },
  {
    q: "Is GST extra?",
    a: `Yes. Prices exclude GST at ${GST_RATE}%. You get a GST invoice for every payment; add your GSTIN to claim input tax credit.`,
  },
  {
    q: "Can my clients buy or sell funds through it?",
    a: `No. ${PRODUCT} shows investments; it never places orders, holds money or moves units. Transactions stay with your existing platforms.`,
  },
  {
    q: "How do I cancel?",
    a: "From Settings, at any time. You keep access until the end of the month you paid for. The refund and cancellation policy has the details.",
  },
];

// ---------------------------------------------------------------- pages

export type SitePage = { href: string; title: string; blurb: string };

/** How to reach the company: address, phone and email (payment providers check for this page). */
export const CONTACT_PAGE: SitePage = { href: "/contact", title: "Contact us", blurb: "Email, phone and address, and who to write to for what." };

/** The legal pages, in the order the footer lists them. */
export const LEGAL_PAGES: SitePage[] = [
  { href: "/terms", title: "Terms of Service", blurb: "The agreement between a firm and us." },
  { href: "/privacy", title: "Privacy Policy", blurb: "How we handle the personal data of firms, their staff and visitors to this site." },
  { href: "/dpa", title: "Data Processing Agreement", blurb: "How we process a firm's client data on its behalf." },
  { href: "/refunds", title: "Refunds and Cancellation", blurb: "Billing, cancelling and when money is refunded." },
  { href: "/delivery", title: "Shipping and Delivery", blurb: "How the service is delivered: online, nothing is shipped." },
  { href: "/grievance", title: "Grievance Officer", blurb: "Who to write to with a complaint, and how fast we answer." },
  { href: "/security", title: "Security", blurb: "Where data is kept, how it is encrypted and backed up." },
];

/** Every public page, for the sitemap. */
export const PUBLIC_PAGES: SitePage[] = [
  { href: "/", title: PRODUCT, blurb: "Portfolio software for mutual fund distributors." },
  { href: "/pricing", title: "Pricing", blurb: "Plans by number of clients." },
  CONTACT_PAGE,
  ...LEGAL_PAGES,
];

/** Signed-in parts of the app and each firm's own pages (/p/<name>), kept out of search engines. */
export const PRIVATE_PATHS = [
  "/api/", "/admin", "/my", "/dashboard", "/clients", "/reports", "/business", "/engage", "/rta", "/goals", "/research",
  "/calculators", "/settings", "/p/", "/embed/", "/unsubscribe/",
];
