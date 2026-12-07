"use client";
import { Ban, CheckCircle2, Clock, Hand, Loader2, Trophy } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { dateOf } from "@/lib/format";
import type { Basis, Party, RateRow } from "@/lib/types";
import { cn } from "@/lib/utils";

export type RateStatus = "rejected" | "confirmed" | "awaiting" | "stale";

export function rateStatus(r: RateRow): RateStatus {
  if (r.rejected_by_owner) return "rejected"; // wins over everything: never confirmable, never used for costing
  if (r.stale) return "stale";
  return r.confirmed_by_owner ? "confirmed" : "awaiting";
}

// Colour + icon + word, never colour alone.
const STATUS: Record<RateStatus, { label: string; icon: typeof CheckCircle2; className: string }> = {
  confirmed: { label: "Confirmed", icon: CheckCircle2, className: "bg-emerald-100 text-emerald-800 border-emerald-300" },
  awaiting: { label: "Awaiting your OK", icon: Hand, className: "bg-amber-100 text-amber-900 border-amber-300" },
  stale: { label: "Stale", icon: Clock, className: "bg-slate-200 text-slate-700 border-slate-400" },
  rejected: { label: "Rejected", icon: Ban, className: "bg-red-100 text-red-800 border-red-300" },
};

const BASIS: Record<Basis, string> = { delivered: "Delivered", ex_works: "Ex-works" };

export function RateTable({
  rows,
  parties,
  bestId,
  replacedIds,
  confirming,
  onConfirm,
}: {
  rows: RateRow[];
  parties: Record<string, Party>;
  bestId: string | null;
  replacedIds: Set<string>;
  confirming: Set<string>;
  onConfirm: (r: RateRow) => void;
}) {
  return (
    <div className="overflow-x-auto rounded-lg border bg-card">
      <table className="w-full text-base">
        <thead className="bg-muted/60 text-left text-sm text-muted-foreground">
          <tr>
            <th className="px-3 py-2 font-medium">Supplier</th>
            <th className="px-3 py-2 font-medium">City</th>
            <th className="px-3 py-2 font-medium">Material</th>
            <th className="px-3 py-2 font-medium text-right">Rs/kg ex GST</th>
            <th className="px-3 py-2 font-medium">Basis</th>
            <th className="px-3 py-2 font-medium text-right">Landed Rs/kg</th>
            <th className="px-3 py-2 font-medium">Valid until</th>
            <th className="px-3 py-2 font-medium">Status</th>
            <th className="px-3 py-2 font-medium">Reliability</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((r) => {
            const party = parties[r.party_id];
            const st = STATUS[rateStatus(r)];
            const Icon = st.icon;
            // Mock rows carry reliability (null = new supplier). Live rows do not yet, so use the party's.
            const reliability =
              r.reliability !== undefined ? r.reliability : party?.reliability ?? (party?.is_new ? null : undefined);
            const best = r.id === bestId;
            const replaced = replacedIds.has(r.id);
            const busy = confirming.has(r.id);
            return (
              <tr key={r.id} className={cn("border-t", best && "bg-emerald-50/70", (rateStatus(r) === "stale" || rateStatus(r) === "rejected" || replaced) && "text-muted-foreground")}>
                <td className="px-3 py-3 font-semibold">
                  <div className="flex items-center gap-2">
                    {r.party_name ?? party?.name ?? r.party_id}
                    {best && (
                      <Badge className="bg-emerald-600 text-white text-sm">
                        <Trophy /> Best
                      </Badge>
                    )}
                  </div>
                </td>
                <td className="px-3 py-3">{party?.city ?? "-"}</td>
                <td className="px-3 py-3 whitespace-nowrap">{r.material}</td>
                <td className="px-3 py-3 text-right tabular-nums">{r.rate_per_kg_ex_gst}</td>
                <td className="px-3 py-3">{BASIS[r.basis] ?? r.basis}</td>
                <td className="px-3 py-3 text-right tabular-nums text-lg font-bold">
                  {r.landed_per_kg ?? <span className="text-sm font-normal text-muted-foreground">not given</span>}
                </td>
                <td className="px-3 py-3">{dateOf(r.valid_until)}</td>
                <td className="px-3 py-3">
                  <div className="flex flex-wrap items-center gap-2">
                    <Badge variant="outline" className={cn("text-sm", st.className)}>
                      <Icon /> {st.label}
                    </Badge>
                    {replaced && (
                      <span className="text-sm text-muted-foreground">Older quote, replaced by a newer one</span>
                    )}
                    {rateStatus(r) === "awaiting" && (
                      <Button size="sm" disabled={busy} onClick={() => onConfirm(r)}>
                        {busy ? <Loader2 className="animate-spin" /> : <CheckCircle2 />} Confirm
                      </Button>
                    )}
                  </div>
                </td>
                <td className="px-3 py-3">
                  {reliability == null ? (
                    // "new" only when the party is marked new; otherwise the API simply has no score for it.
                    <span className="text-muted-foreground">{party?.is_new ? "new, no data" : "not available"}</span>
                  ) : (
                    <span className="tabular-nums">{reliability}</span>
                  )}
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}
