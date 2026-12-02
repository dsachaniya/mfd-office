"use client";

import { HealthView } from "@/components/health";
import { PageHeader } from "@/components/ui";

export default function AnalysisPage() {
  return (
    <>
      <PageHeader title="Analysis" hint="How well spread your funds are, what is worth a look, and how every return is worked out." />
      <HealthView who={{}} />
    </>
  );
}
