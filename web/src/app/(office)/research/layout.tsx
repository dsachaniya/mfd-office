"use client";

import { SubNav } from "@/components/ui";

const RESEARCH = [
  { href: "/research/schemes", label: "Schemes" },
  { href: "/research/compare", label: "Compare" },
  { href: "/research/overlap", label: "Overlap" },
  { href: "/research/returns", label: "Returns" },
  { href: "/research/news", label: "News & insights" },
];

export default function ResearchLayout({ children }: { children: React.ReactNode }) {
  return (
    <>
      <SubNav items={RESEARCH} />
      {children}
    </>
  );
}
