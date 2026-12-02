import { Shell } from "@/components/shell";

/** /onboarding sits outside (office) but is an office page: the same shell. */
export default function OnboardingLayout({ children }: { children: React.ReactNode }) {
  return <Shell audience="office">{children}</Shell>;
}
