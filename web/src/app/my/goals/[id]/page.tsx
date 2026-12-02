"use client";

import { useParams } from "next/navigation";
import { GoalDetail } from "@/components/goal-views";

export default function MyGoalPage() {
  const { id } = useParams<{ id: string }>();
  return <GoalDetail id={Number(id)} backHref="/my/goals" />;
}
