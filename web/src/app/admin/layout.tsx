import { Shell } from "@/components/shell";

export default function AdminLayout({ children }: { children: React.ReactNode }) {
  return <Shell audience="admin">{children}</Shell>;
}
