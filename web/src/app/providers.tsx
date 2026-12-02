"use client";

import { keepPreviousData, MutationCache, QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MotionConfig } from "motion/react";
import { useState } from "react";
import { Toaster, toast } from "sonner";
import { useTheme } from "@/lib/theme";

declare module "@tanstack/react-query" {
  interface Register {
    /** `meta: { toast: "Client added" }` on a mutation shows that line when it succeeds. */
    mutationMeta: { toast?: string };
  }
}

export default function Providers({ children }: { children: React.ReactNode }) {
  const [client] = useState(
    () =>
      new QueryClient({
        defaultOptions: {
          // keep showing the last answer while a filter change loads, so nothing flashes
          queries: { staleTime: 30_000, refetchOnWindowFocus: false, retry: 1, placeholderData: keepPreviousData },
        },
        mutationCache: new MutationCache({
          onSuccess: (_data, _vars, _ctx, mutation) => {
            if (mutation.meta?.toast) toast.success(mutation.meta.toast);
          },
        }),
      }),
  );
  const { resolved } = useTheme();
  return (
    <QueryClientProvider client={client}>
      <MotionConfig reducedMotion="user">{children}</MotionConfig>
      <Toaster theme={resolved} position="top-center" richColors closeButton toastOptions={{ className: "!rounded-xl" }} />
    </QueryClientProvider>
  );
}
