"use client";
import { Bell, Clock, Info, ShieldAlert, TrendingUp } from "lucide-react";
import { ErrorNote } from "@/components/state";
import { api } from "@/lib/api";
import { dateOf } from "@/lib/format";
import type { Alert, AlertKind } from "@/lib/types";
import { usePoll } from "@/lib/use-poll";

// GET /alerts (T3.5): stale confirmed rates and big monthly price moves, worked out by the API from stored data.
// The message is the API's, shown as is. Nothing to show = no card; a failed load is shown, never hidden as "none".
const KIND: Record<AlertKind, { label: string; icon: typeof Bell; className: string }> = {
  stale_rate: { label: "Stale rate", icon: Clock, className: "text-slate-700" },
  price_move: { label: "Price move", icon: TrendingUp, className: "text-amber-800" },
  guardrail: { label: "Guardrail", icon: ShieldAlert, className: "text-red-800" },
  info: { label: "Note", icon: Info, className: "text-sky-800" },
};

export function AlertsCard() {
  const alerts = usePoll(() => api.get<Alert[]>("/alerts"), 10000);

  const list = [...(alerts.data ?? [])].reverse(); // the API sends oldest first; newest on top here
  if (alerts.error && list.length === 0)
    return <ErrorNote message={`Could not load alerts: ${alerts.error}`} />;
  if (list.length === 0) return null;
  return (
    <section aria-label="Alerts" className="rounded-lg border border-amber-300 bg-amber-50/60 p-4">
      <h2 className="mb-2 flex items-center gap-2 text-lg font-semibold text-amber-900">
        <Bell className="size-5" /> Alerts ({list.length})
      </h2>
      {alerts.error && <p className="mb-2 text-sm text-red-700">Not refreshed: {alerts.error}</p>}
      <ul className="space-y-2">
        {list.map((a) => {
          const k = KIND[a.kind] ?? KIND.info;
          const Icon = k.icon;
          return (
            <li key={a.id} className="flex items-start gap-2">
              <Icon className={`mt-0.5 size-5 shrink-0 ${k.className}`} />
              <div>
                <span className={`font-semibold ${k.className}`}>{k.label}:</span> {a.message}{" "}
                <span className="text-sm text-muted-foreground">({dateOf(a.created_at)})</span>
              </div>
            </li>
          );
        })}
      </ul>
    </section>
  );
}
