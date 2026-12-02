/**
 * Calculator maths. Small pure functions, the same conventions as the goal
 * analysis on the server (api/app/services/goals.py):
 *  - rates are % a year; money grows monthly at one twelfth of the yearly rate (12% = 1% a month);
 *  - a SIP instalment is paid at the start of each month, the first one today;
 *  - costs inflate once a year: cost × (1 + inflation) ^ years;
 *  - a loan EMI is paid at the end of each month.
 * Every function copes with a zero rate and a zero period.
 */

/** A usable number: blank, NaN and negatives become 0. */
export const clean = (x: unknown): number => {
  const n = typeof x === "number" ? x : Number(x);
  return Number.isFinite(n) && n > 0 ? n : 0;
};

export const toMonths = (years: number) => Math.max(Math.round(clean(years) * 12), 0);
export const monthlyRate = (annualPct: number) => Math.max((Number(annualPct) || 0) / 1200, -0.99);

/** A lump sum after `months` of monthly compounding. */
export function grow(amount: number, annualPct: number, months: number): number {
  return months <= 0 ? amount : amount * (1 + monthlyRate(annualPct)) ** months;
}

/** Today's cost after `years` of inflation, compounded yearly. */
export function inflate(cost: number, inflationPct: number, years: number): number {
  return years <= 0 ? cost : cost * (1 + Math.max(Number(inflationPct) || 0, -99) / 100) ** years;
}

/** Value of `months` instalments paid at the start of each month. */
export function sipFutureValue(monthly: number, annualPct: number, months: number): number {
  if (months <= 0 || !monthly) return 0;
  const i = monthlyRate(annualPct);
  if (Math.abs(i) < 1e-12) return monthly * months;
  return ((monthly * ((1 + i) ** months - 1)) / i) * (1 + i);
}

/** Monthly SIP that grows to `target`; null when there is a target but no month to invest in. */
export function requiredSip(target: number, annualPct: number, months: number): number | null {
  if (target <= 0) return 0;
  if (months <= 0) return null;
  return target / sipFutureValue(1, annualPct, months);
}

/** One investment today that grows to `target`. */
export function requiredLumpsum(target: number, annualPct: number, months: number): number {
  return target <= 0 ? 0 : target / grow(1, annualPct, months);
}

export type GrowthPoint = { year: number; invested: number; value: number };
export type Growth = { invested: number; value: number; gain: number; series: GrowthPoint[] };

/** SIP with an optional step-up: the instalment rises by `stepUpPct` after every 12 instalments. */
export function sip(monthly: number, years: number, annualPct: number, stepUpPct = 0): Growth {
  const months = toMonths(years);
  const i = monthlyRate(annualPct);
  let value = 0, invested = 0, instalment = clean(monthly);
  const series: GrowthPoint[] = [{ year: 0, invested: 0, value: 0 }];
  for (let m = 1; m <= months; m++) {
    value = (value + instalment) * (1 + i); // paid at the start of the month, grows through it
    invested += instalment;
    if (m % 12 === 0 || m === months) series.push({ year: +(m / 12).toFixed(2), invested: Math.round(invested), value: Math.round(value) });
    if (m % 12 === 0) instalment *= 1 + clean(stepUpPct) / 100;
  }
  return { invested, value, gain: value - invested, series };
}

export function lumpsum(amount: number, years: number, annualPct: number): Growth {
  const months = toMonths(years);
  const invested = clean(amount);
  const series: GrowthPoint[] = [];
  for (let m = 0; m <= months; m += 12) series.push({ year: m / 12, invested, value: Math.round(grow(invested, annualPct, m)) });
  if (months % 12) series.push({ year: +(months / 12).toFixed(2), invested, value: Math.round(grow(invested, annualPct, months)) });
  const value = grow(invested, annualPct, months);
  return { invested, value, gain: value - invested, series };
}

/** Equated monthly instalment, paid at the end of each month on a reducing balance. */
export function emi(loan: number, annualPct: number, months: number): number {
  if (loan <= 0 || months <= 0) return 0;
  const i = Math.max((Number(annualPct) || 0) / 1200, 0);
  if (i < 1e-12) return loan / months;
  const k = (1 + i) ** months;
  return (loan * i * k) / (k - 1);
}

export type LoanYear = { year: number; principal: number; interest: number; paid: number; balance: number };
export type Loan = { emi: number; months: number; total: number; interest: number; years: LoanYear[] };

export function loan(amount: number, annualPct: number, years: number): Loan {
  const months = toMonths(years);
  const principal = clean(amount);
  const instalment = emi(principal, annualPct, months);
  const i = Math.max((Number(annualPct) || 0) / 1200, 0);
  const rows: LoanYear[] = [];
  let balance = principal, yearPrincipal = 0, yearInterest = 0, interest = 0;
  for (let m = 1; m <= months && principal > 0; m++) {
    const interestPart = balance * i;
    const principalPart = Math.min(instalment - interestPart, balance);
    balance = Math.max(balance - principalPart, 0);
    yearPrincipal += principalPart;
    yearInterest += interestPart;
    interest += interestPart;
    if (m % 12 === 0 || m === months) {
      if (m === months) balance = 0; // the last paisa of rounding
      rows.push({ year: Math.ceil(m / 12), principal: yearPrincipal, interest: yearInterest, paid: yearPrincipal + yearInterest, balance });
      yearPrincipal = yearInterest = 0;
    }
  }
  return { emi: instalment, months, total: principal + interest, interest, years: rows };
}

export type Plan = {
  months: number; futureCost: number; savingsFuture: number; gap: number;
  /** null: there is a gap and no time left, only a lump sum closes it */
  sip: number | null; lumpsum: number;
};

/** A goal `years` away: what it will cost, what today's savings grow to, and what closes the gap. */
export function plan(costToday: number, years: number, inflationPct: number, returnPct: number, savings = 0): Plan {
  const months = toMonths(years);
  const futureCost = inflate(clean(costToday), inflationPct, months / 12);
  const savingsFuture = grow(clean(savings), returnPct, months);
  const gap = Math.max(futureCost - savingsFuture, 0);
  return { months, futureCost, savingsFuture, gap, sip: requiredSip(gap, returnPct, months), lumpsum: requiredLumpsum(gap, returnPct, months) };
}

export type Retirement = {
  monthsToRetire: number; monthsRetired: number; expenseAtRetirement: number; corpusNeeded: number;
  existingFuture: number; gap: number; sip: number | null; lumpsum: number;
};

/**
 * Corpus needed at retirement = the cost, on that day, of every month's expenses until
 * life expectancy: expenses are drawn at the start of each month and keep rising with
 * inflation, while the corpus left earns the post-retirement return.
 */
export function retirement(
  age: number, retireAge: number, lifeExpectancy: number, monthlyExpense: number,
  inflationPct: number, preReturnPct: number, postReturnPct: number, existing = 0,
): Retirement {
  const monthsToRetire = toMonths(clean(retireAge) - clean(age));
  const monthsRetired = toMonths(clean(lifeExpectancy) - Math.max(clean(retireAge), clean(age)));
  const expenseAtRetirement = inflate(clean(monthlyExpense), inflationPct, monthsToRetire / 12);
  const g = (1 + Math.max(Number(inflationPct) || 0, -99) / 100) ** (1 / 12) - 1; // inflation, a month
  const q = (1 + g) / (1 + monthlyRate(postReturnPct));
  const factor = Math.abs(q - 1) < 1e-12 ? monthsRetired : (1 - q ** monthsRetired) / (1 - q);
  const corpusNeeded = expenseAtRetirement * factor;
  const existingFuture = grow(clean(existing), preReturnPct, monthsToRetire);
  const gap = Math.max(corpusNeeded - existingFuture, 0);
  return {
    monthsToRetire, monthsRetired, expenseAtRetirement, corpusNeeded, existingFuture, gap,
    sip: requiredSip(gap, preReturnPct, monthsToRetire), lumpsum: requiredLumpsum(gap, preReturnPct, monthsToRetire),
  };
}
