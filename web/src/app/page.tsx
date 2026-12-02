"use client";

import { useRouter } from "next/navigation";
import { useEffect } from "react";
import { useMe } from "@/lib/session";

export default function Home() {
  const { data: me, isError } = useMe();
  const router = useRouter();
  useEffect(() => {
    if (isError) router.replace("/login");
    else if (me) router.replace(me.role === "client" ? "/my" : "/dashboard");
  }, [me, isError, router]);
  return null;
}
