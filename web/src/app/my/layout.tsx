import { Shell } from "@/components/shell";

export default function InvestorLayout({ children }: { children: React.ReactNode }) {
  return <Shell audience="client">{children}</Shell>;
}
