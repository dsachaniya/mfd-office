"use client";

import { useParams } from "next/navigation";
import { GoalDetail } from "@/components/goal-views";

export default function GoalPage() {
  const { id } = useParams<{ id: string }>();
  return <GoalDetail id={Number(id)} backHref="/goals" office />;
}
