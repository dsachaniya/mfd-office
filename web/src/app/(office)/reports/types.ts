/** A row of GET /api/portfolio/holdings. */
export type HoldingRow = {
  client_id: number; client: string | null; folio_id: number; folio_no: string; scheme_id: number; scheme: string;
  amc: string | null; category: string; sub_category: string | null; is_elss: boolean; units: number;
  avg_cost: number | null; cost: number; nav: number; nav_date: string | null; value: number; gain: number;
  abs_return: number | null; xirr: number | null;
};

/** Which funds a report counts: bought through the firm, held elsewhere, or both. */
export type Held = "agent" | "all" | "external";

export const HELD_OPTIONS: { value: Held; label: string }[] = [
  { value: "agent", label: "Bought through us" },
  { value: "all", label: "Everything held" },
  { value: "external", label: "Held elsewhere" },
];

/** The tax columns every gains row carries (services/tax.lot_fields). */
export type TaxFields = {
  line: string; section: string; rate: string; period: "before" | "after" | null; acquired: "BE" | "AE";
  grandfathered: boolean; fmv_missing: boolean; indexed: boolean; fmv_nav: number | null; fmv: number | null;
  cost_for_tax: number; taxable_gain: number;
};

export type GainSplit = {
  equity_short: number; equity_long: number; other_short: number; other_long: number;
  short: number; long: number; cost: number; proceeds: number; gain: number; taxable_gain: number;
};

export type GainRow = TaxFields & {
  client_id: number; client: string | null; pan: string | null; scheme: string; isin: string | null; category: string;
  folio_no: string; buy_date: string; sell_date: string; days_held: number; units: number; cost: number;
  proceeds: number; gain: number; term: "short" | "long"; asset: "equity" | "other";
};

/** One line of the Schedule CG summary. */
export type CgLine = {
  line: string; label: string; period: "before" | "after" | null; section: string; rate: string; lots: number;
  proceeds: number; cost: number; cost_for_tax: number; gain: number; taxable_gain: number; profit: number; loss: number;
};

/** The 112A exemption is each investor's own; these are worked out per investor. */
export type Exemption112A = { ltcg_112a: number; exemption_used: number; ltcg_112a_taxable: number };

export type ScheduleCg = Exemption112A & {
  lines: CgLine[]; short_term: number; long_term: number; exemption_limit: number; investors: number;
  by_client: Record<string, Exemption112A>;
};

/** One Schedule 112A row as the income tax utility takes it: ISIN-wise for units bought on or before
 *  31 Jan 2018 (BE), one consolidated row for those bought after (AE: no ISIN, units or price). */
export type Row112A = {
  client_id: number; client?: string | null; scheme_id: number | null; scheme: string | null; schemes: string[]; lots: number;
  period: "before" | "after" | null; transferred: "BE" | "AE"; sell_date: string | null;
  fmv_missing: boolean; acquired: "BE" | "AE"; isin: string; name: string; units: number | null; sale_price: number | null;
  full_value: number; cost_without_indexation: number; cost: number; lower_of_6_and_11: number | null;
  fmv_per_unit: number | null; fmv_total: number | null; expenses: number; deductions: number; balance: number;
  taxable_gain: number;
};

/** A sale of more units than the purchases on file explain (services/reports.unexplained_sales): FIFO has no lot
 *  for those units, so they are in no gain, Schedule CG line or Schedule 112A row. */
export type GapRow = {
  kind: "oversold"; client_id: number; client: string | null; folio_id: number | null; folio_no: string | null;
  scheme_id: number | null; scheme: string | null; isin: string | null; date: string; units: number;
  transaction_id: number | null; type: string; sale_value: number | null; message: string;
};

/** The unexplained sales added up: how many, the units and the sale value left out of every figure. */
export type Unexplained = { sales: number; units: number; sale_value: number };

export type CapitalGains = {
  fy: string; years: string[]; start: string; end: string; held: Held; rows: GainRow[]; summary: GainSplit;
  taxable: GainSplit; by_client: (GainSplit & Exemption112A & { client_id: number; client: string | null })[];
  schedule_cg: ScheduleCg; schedule_112a: Row112A[]; warnings: string[]; disclaimer: string;
  data_gaps: GapRow[]; unexplained: Unexplained;
};

export type UnrealisedPart = { cost: number; value: number; gain: number; short: number; long: number; taxable_gain: number; lots: number };

export type TaxPackage = {
  client: { id: number; name: string; pan: string | null };
  fy: string; assessment_year: string; years: string[]; start: string; end: string; as_on: string; held: Held; held_label: string;
  realised: { summary: GainSplit; taxable: GainSplit; lots: number };
  schedule_cg: ScheduleCg; schedule_112a: Row112A[];
  unrealised: UnrealisedPart & { elss_locked: UnrealisedPart; elss_free: UnrealisedPart; not_elss: UnrealisedPart };
  data_gaps: GapRow[]; unexplained: Unexplained; provisional: boolean; warnings: string[]; disclaimer: string;
};

export const PERIOD_LABEL: Record<string, string> = { before: "Before 23 Jul 2024", after: "On or after 23 Jul 2024" };
