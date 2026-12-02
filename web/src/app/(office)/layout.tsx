import { Shell } from "@/components/shell";

export default function OfficeLayout({ children }: { children: React.ReactNode }) {
  return <Shell audience="office">{children}</Shell>;
}
