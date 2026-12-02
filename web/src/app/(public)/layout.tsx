import type { Metadata } from "next";
import { PRODUCT } from "@/lib/legal";
import { PublicFrame } from "./chrome";

export const metadata: Metadata = {
  title: { template: `%s · ${PRODUCT}`, default: PRODUCT },
};

/** Pricing and the legal pages: readable without signing in, in the product's own look. */
export default function PublicLayout({ children }: { children: React.ReactNode }) {
  return <PublicFrame>{children}</PublicFrame>;
}
