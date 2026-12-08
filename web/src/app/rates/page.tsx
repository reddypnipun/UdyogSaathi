"use client";
import { useEffect, useState } from "react";
import { CheckCircle2, XCircle } from "lucide-react";
import { AlertsCard } from "@/components/rates/alerts-card";
import { MarketCard } from "@/components/rates/market-card";
import { RateTable, rateStatus } from "@/components/rates/rate-table";
import { Empty, ErrorNote, Loading } from "@/components/state";
import { api } from "@/lib/api";
import type { ConfirmOut, Party, RateRow } from "@/lib/types";
import { usePoll } from "@/lib/use-poll";

type Outcome = { kind: "ok" | "error"; text: string };

// Sort key only (display order). Rows the API gave no landed cost for go last. No business maths here.
function landedKey(r: RateRow): number {
  const n = r.landed_per_kg != null ? Number(r.landed_per_kg) : NaN;
  return Number.isNaN(n) ? Number.POSITIVE_INFINITY : n;
}

export default function RatesPage() {
  const rates = usePoll(() => api.get<RateRow[]>("/rates?include_unconfirmed=true&include_rejected=true"), 5000);
  const [parties, setParties] = useState<Record<string, Party>>({});
  const [confirmed, setConfirmed] = useState<Set<string>>(new Set()); // optimistic
  const [confirming, setConfirming] = useState<Set<string>>(new Set());
  const [outcome, setOutcome] = useState<Outcome | null>(null);

  useEffect(() => {
    api
      .get<Party[]>("/parties")
      .then((ps) => setParties(Object.fromEntries(ps.map((p) => [p.id, p]))))
      .catch(() => {}); // fall back to party ids
  }, []);

  const nameOf = (r: RateRow) => r.party_name ?? parties[r.party_id]?.name ?? r.party_id;

  async function confirm(r: RateRow) {
    setOutcome(null);
    setConfirming((s) => new Set(s).add(r.id));
    setConfirmed((s) => new Set(s).add(r.id));
    try {
      await api.post<ConfirmOut>(`/rates/${encodeURIComponent(r.id)}/confirm`);
      setOutcome({ kind: "ok", text: `Confirmed ${nameOf(r)} at Rs ${r.rate_per_kg_ex_gst}/kg. The agent can now use it.` });
      rates.refresh();
    } catch (e) {
      setConfirmed((s) => {
        const n = new Set(s);
        n.delete(r.id);
        return n;
      });
      setOutcome({ kind: "error", text: `Could not confirm: ${e instanceof Error ? e.message : String(e)}` });
    } finally {
      setConfirming((s) => {
        const n = new Set(s);
        n.delete(r.id);
        return n;
      });
    }
  }

  const live = (rates.data ?? []).map((r) => (confirmed.has(r.id) ? { ...r, confirmed_by_owner: true } : r));
  const rows = [...live].sort((a, b) => landedKey(a) - landedKey(b));
  // A supplier's newer confirmed quote replaces the older one (engine/cost.py latest_per_supplier: latest quoted_on,
  // a later entry wins a tie), so the older row is never "Best". Ordering only, no maths. TODO(Tarang): send this
  // as a flag from GET /rates so the rule lives in one place.
  const replaced = replacedIds(live);
  // "Best" = cheapest landed among confirmed, fresh, current rates. Rows are already sorted by landed cost.
  const best = rows.find(
    (r) => rateStatus(r) === "confirmed" && !replaced.has(r.id) && landedKey(r) !== Number.POSITIVE_INFINITY
  );

  return (
    <div className="flex flex-col gap-4">
      <div>
        <h1 className="text-3xl font-bold">Rate book</h1>
        <p className="text-muted-foreground">
          Every supplier rate the agent has filed, cheapest landed cost first. Only confirmed rates are used for quotes; rejected ones never are.
        </p>
      </div>

      <AlertsCard />

      <MarketCard />

      {outcome && (
        <div
          role="status"
          className={
            outcome.kind === "ok"
              ? "flex items-center gap-2 rounded-md border border-emerald-300 bg-emerald-50 px-4 py-3 text-lg text-emerald-900"
              : "flex items-center gap-2 rounded-md border border-red-300 bg-red-50 px-4 py-3 text-lg text-red-900"
          }
        >
          {outcome.kind === "ok" ? <CheckCircle2 className="size-6" /> : <XCircle className="size-6" />}
          {outcome.text}
        </div>
      )}

      {rates.loading && <Loading />}
      {rates.error && <ErrorNote message={rates.error} />}
      {!rates.loading && !rates.error && rows.length === 0 && <Empty>No rates yet. Forward a supplier voice note.</Empty>}
      {rows.length > 0 && (
        <RateTable rows={rows} parties={parties} bestId={best?.id ?? null} replacedIds={replaced} confirming={confirming} onConfirm={confirm} />
      )}
    </div>
  );
}

function replacedIds(rates: RateRow[]): Set<string> {
  const latest = new Map<string, RateRow>();
  for (const r of rates) {
    if (!r.confirmed_by_owner || r.rejected_by_owner || !r.quoted_on) continue; // a rejected rate never replaces an older one
    const k = `${r.party_id}|${r.material.toLowerCase()}`;
    const cur = latest.get(k);
    if (!cur || r.quoted_on >= (cur.quoted_on ?? "")) latest.set(k, r);
  }
  const out = new Set<string>();
  for (const r of rates) {
    const cur = latest.get(`${r.party_id}|${r.material.toLowerCase()}`);
    if (r.confirmed_by_owner && !r.rejected_by_owner && cur && cur.id !== r.id) out.add(r.id);
  }
  return out;
}
