const inrFmt = new Intl.NumberFormat("en-IN", { maximumFractionDigits: 0 });
const inr2Fmt = new Intl.NumberFormat("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 });

type N = number | null | undefined;

/** ₹12,34,567 */
export const inr = (n: N) => (n == null ? "–" : `${n < -0.5 ? "-" : ""}₹${inrFmt.format(Math.abs(n))}`);
/** ₹12,34,567.89 */
export const inr2 = (n: N) => (n == null ? "–" : `${n < 0 ? "-" : ""}₹${inr2Fmt.format(Math.abs(n))}`);
/** ₹1.23 Cr, ₹4.5 L, ₹12,345 */
export function inrShort(n: N): string {
  if (n == null) return "–";
  const a = Math.abs(n);
  const sign = n < 0 ? "-" : "";
  if (a >= 1e7) return `${sign}₹${(a / 1e7).toFixed(2)} Cr`;
  if (a >= 1e5) return `${sign}₹${(a / 1e5).toFixed(2)} L`;
  return inr(n);
}
export const num = (n: N, digits = 2) =>
  n == null ? "–" : new Intl.NumberFormat("en-IN", { minimumFractionDigits: digits, maximumFractionDigits: digits }).format(n);
export const pct = (n: N, digits = 2) => (n == null ? "–" : `${n.toFixed(digits)}%`);
/** 05 Mar 2026 */
export function fmtDate(d: string | Date | null | undefined): string {
  if (!d) return "–";
  const date = typeof d === "string" ? new Date(d) : d;
  return date.toLocaleDateString("en-IN", { day: "2-digit", month: "short", year: "numeric" });
}
export const monthLabel = (d: string) => new Date(d).toLocaleDateString("en-IN", { month: "short", year: "2-digit" });
export const today = () => new Date().toISOString().slice(0, 10);
/** Text colour class for a gain or loss. */
export const tone = (n: N) => (n == null || n === 0 ? "" : n > 0 ? "text-gain" : "text-loss");
export const titleCase = (s: string) => s.replace(/_/g, " ").replace(/^\w/, (c) => c.toUpperCase());
