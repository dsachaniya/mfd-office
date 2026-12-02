import { redirect } from "next/navigation";

type Props = { searchParams: Promise<Record<string, string | string[] | undefined>> };

/** /reports has no page of its own: it opens the valuation, keeping a client or family from the link. */
export default async function ReportsIndex({ searchParams }: Props) {
  redirect(withQuery("/reports/valuation", await searchParams));
}

/** `path` with the link's query string kept (repeated keys too). */
function withQuery(path: string, params: Record<string, string | string[] | undefined>): string {
  const q = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) for (const one of [v].flat()) if (one != null) q.append(k, one);
  const s = q.toString();
  return s ? `${path}?${s}` : path;
}
