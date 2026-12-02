import { redirect } from "next/navigation";

type Props = { searchParams: Promise<Record<string, string | string[] | undefined>> };

/**
 * Opportunities is a business page; this old address forwards there, query string kept.
 * The view itself stays in ./view.tsx, which /business/opportunities renders.
 */
export default async function OldOpportunities({ searchParams }: Props) {
  const q = new URLSearchParams();
  for (const [k, v] of Object.entries(await searchParams)) for (const one of [v].flat()) if (one != null) q.append(k, one);
  const s = q.toString();
  redirect(s ? `/business/opportunities?${s}` : "/business/opportunities");
}
