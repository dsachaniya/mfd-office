"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import clsx from "clsx";
import { Bell, Check, RefreshCw } from "lucide-react";
import { AnimatePresence, motion } from "motion/react";
import Link from "next/link";
import { useEffect, useRef, useState } from "react";
import { api } from "@/lib/api";
import { fmtDate } from "@/lib/format";
import { allowsMenu, isOffice, useArn, useHierarchyMe, useMe } from "@/lib/session";
import { motion as tokens } from "@/lib/tokens";
import { Button, ErrorNote, Modal, useIsPhone } from "./ui";

export type AlertSeverity = "info" | "warning" | "critical";

/** One alert as GET /alerts/count lists it (investors get fewer fields). */
export type BellAlert = {
  id: number;
  kind: string;
  kind_label: string;
  severity: AlertSeverity;
  title: string;
  detail: string | null;
  client: string | null;
  due_on: string | null;
};
type Count = { open: number; critical: number; mine: number; latest: BellAlert[] };

export const SEVERITY_LABEL: Record<AlertSeverity, string> = { critical: "Urgent", warning: "Needs action", info: "For information" };
export const SEVERITY_TONE: Record<AlertSeverity, "red" | "amber" | "blue"> = { critical: "red", warning: "amber", info: "blue" };
const DOT: Record<AlertSeverity, string> = { critical: "bg-loss", warning: "bg-amber-500", info: "bg-sky-500" };

/** Where the full list lives for each role (the platform owner has only this panel). */
const PAGE: Record<string, string | null> = { partner: "/alerts", staff: "/alerts", rm: "/alerts", subbroker: "/alerts", client: "/my/alerts", owner: null };

/** The query the bell, the Alerts pages and their actions share; invalidate ["alerts"] after a change. */
export function useAlertCount() {
  const { data: me } = useMe();
  const { arnId } = useArn();
  const office = isOffice(me);
  const { data: rights } = useHierarchyMe(office);
  const arn = office ? arnId : null;
  return useQuery({
    queryKey: ["alerts", "count", arn],
    queryFn: () => api.get<Count>("/alerts/count", { arn_id: arn }),
    // an office login without the Alerts menu would be refused
    enabled: !!me && (!office || allowsMenu(rights, "alerts")),
    staleTime: 60_000,
    refetchInterval: 5 * 60_000,
  });
}

/**
 * A bell with the number of open alerts, red when any is urgent. It opens a short list of the most
 * pressing ones with a link to the full page: the office's /alerts, an investor's /my/alerts. For the
 * platform owner, whose watchdog alerts have no page, the list has Done buttons and Check now.
 */
export function AlertsBell({ className, align = "right" }: { className?: string; /** which edge the desktop panel lines up with */ align?: "left" | "right" }) {
  const { data: me } = useMe();
  const { data } = useAlertCount();
  const { data: rights } = useHierarchyMe(isOffice(me));
  const phone = useIsPhone();
  const [open, setOpen] = useState(false);
  const box = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!open || phone) return;
    const onDown = (e: MouseEvent) => box.current && !box.current.contains(e.target as Node) && setOpen(false);
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && setOpen(false);
    document.addEventListener("mousedown", onDown);
    window.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("mousedown", onDown);
      window.removeEventListener("keydown", onKey);
    };
  }, [open, phone]);

  if (!me || (isOffice(me) && !allowsMenu(rights, "alerts"))) return null;
  const count = data?.open ?? 0;
  const urgent = (data?.critical ?? 0) > 0;
  const label = count ? `Alerts, ${count} open${urgent ? `, ${data?.critical} urgent` : ""}` : "Alerts, none open";

  return (
    <div ref={box} className={clsx("relative", className)}>
      <button
        type="button"
        aria-label={label}
        title={label}
        aria-expanded={open}
        onClick={() => setOpen((v) => !v)}
        className="relative inline-flex h-9 w-9 items-center justify-center rounded-xl text-muted transition-colors hover:bg-surface-2 hover:text-ink"
      >
        <Bell size={18} />
        {count > 0 && (
          <span
            className={clsx(
              "absolute -right-0.5 -top-0.5 min-w-[18px] rounded-full px-1 text-center text-[10px] font-semibold leading-[18px] text-white",
              urgent ? "bg-loss" : "bg-brand",
            )}
          >
            {count > 99 ? "99+" : count}
          </span>
        )}
      </button>
      {phone ? (
        <Modal title="Alerts" open={open} onClose={() => setOpen(false)}>
          <BellList role={me.role} data={data} onNavigate={() => setOpen(false)} />
        </Modal>
      ) : (
        <AnimatePresence>
          {open && (
            <motion.div
              initial={{ opacity: 0, y: -4 }}
              animate={{ opacity: 1, y: 0 }}
              exit={{ opacity: 0, y: -4 }}
              transition={{ duration: tokens.fast / 1000, ease: tokens.easeOut }}
              className={clsx(
                "absolute z-50 mt-2 w-96 max-w-[calc(100vw-2rem)] rounded-2xl border border-line bg-surface p-3 shadow-pop",
                align === "left" ? "left-0" : "right-0",
              )}
            >
              <p className="mb-2 px-1 text-sm font-semibold">Alerts</p>
              <BellList role={me.role} data={data} onNavigate={() => setOpen(false)} />
            </motion.div>
          )}
        </AnimatePresence>
      )}
    </div>
  );
}

function BellList({ role, data, onNavigate }: { role: string; data: Count | undefined; onNavigate: () => void }) {
  const client = useQueryClient();
  const owner = role === "owner";
  const page = PAGE[role] ?? null;
  const refresh = () => client.invalidateQueries({ queryKey: ["alerts"] });
  const done = useMutation({ mutationFn: (id: number) => api.post(`/alerts/${id}/done`), onSuccess: refresh });
  const check = useMutation({ meta: { toast: "Checked" }, mutationFn: () => api.post("/alerts/platform/run"), onSuccess: refresh });
  const items = data?.latest ?? [];

  return (
    <div>
      <ErrorNote error={done.error ?? check.error} />
      {items.length === 0 ? (
        <p className="px-1 py-3 text-sm text-muted">{role === "client" ? "Nothing needs your attention right now." : "No open alerts."}</p>
      ) : (
        <ul className="max-h-96 divide-y divide-line overflow-y-auto">
          {items.map((a) => (
            <li key={a.id} className="flex items-start gap-2.5 px-1 py-2.5">
              <span className={clsx("mt-1.5 h-2 w-2 shrink-0 rounded-full", DOT[a.severity])} title={SEVERITY_LABEL[a.severity]} />
              <div className="min-w-0 flex-1">
                <p className="text-sm font-medium leading-snug">{a.title}</p>
                <p className="mt-0.5 truncate text-xs text-muted">
                  {[a.client, a.due_on ? fmtDate(a.due_on) : null, a.kind_label].filter(Boolean).join(" · ")}
                </p>
              </div>
              {owner && (
                <Button small variant="ghost" aria-label={`Mark "${a.title}" done`} disabled={done.isPending} onClick={() => done.mutate(a.id)}>
                  <Check size={14} />
                </Button>
              )}
            </li>
          ))}
        </ul>
      )}
      <div className="mt-2 flex items-center justify-between gap-2 border-t border-line px-1 pt-2.5">
        {data && data.open > items.length ? <span className="text-xs text-muted">{data.open} open in all</span> : <span />}
        {page ? (
          <Link href={page} onClick={onNavigate} className="text-sm font-medium text-brand hover:underline">
            See all alerts
          </Link>
        ) : owner ? (
          <Button small onClick={() => check.mutate()} disabled={check.isPending}>
            <RefreshCw size={13} /> Check now
          </Button>
        ) : null}
      </div>
    </div>
  );
}
