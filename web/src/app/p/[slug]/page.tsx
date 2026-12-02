"use client";

import { useQuery } from "@tanstack/react-query";
import { useParams } from "next/navigation";
import { type Brand, SignIn } from "@/components/sign-in";
import { Empty, Loading } from "@/components/ui";
import { api } from "@/lib/api";

/** An agent's own sign-in link: /p/<their-name>. */
export default function BrandedSignIn() {
  const { slug } = useParams<{ slug: string }>();
  const { data, isLoading, isError } = useQuery({
    queryKey: ["brand", slug],
    queryFn: () => api.get<Brand>(`/public/brand/${encodeURIComponent(slug)}`),
    retry: false,
  });
  if (isLoading) return <Loading />;
  if (isError || !data)
    return (
      <div className="mx-auto max-w-md p-10">
        <Empty>This sign-in link is not in use. Check the link your adviser sent you.</Empty>
      </div>
    );
  return <SignIn brand={data} />;
}
