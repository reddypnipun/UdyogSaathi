"use client";
import { useCallback, useEffect, useMemo, useState } from "react";
import { Loader2, RefreshCw, Search, TriangleAlert } from "lucide-react";
import { FreightComparisonList, SupplierComparisonList } from "@/components/procurement/supplier-comparison";
import { MarketBenchmarkCard } from "@/components/procurement/market-benchmark";
import { rateStatus } from "@/lib/procurement";
import { hostedClient as client } from "@/lib/hosted/runtime";
import type { Alert, FreightRow, MarketQuote, Party, RateRow } from "@/lib/types";
import { dateTimeOf } from "@/lib/format";
import { errorText, scoped } from "./shared";

function landedKey(r: RateRow): number {
  const n = r.landed_per_kg != null ? Number(r.landed_per_kg) : NaN;
  return Number.isNaN(n) ? Number.POSITIVE_INFINITY : n;
}

/** Display-order rule mirrored from the local rate book: a supplier's newest confirmed quote replaces older ones. */
export function replacedRateIds(rates: RateRow[]): Set<string> {
  const latest = new Map<string, RateRow>();
  for (const r of rates) {
    if (!r.confirmed_by_owner || r.rejected_by_owner || !r.quoted_on) continue;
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

type KindFilter = "all" | "suppliers" | "transporters";

export function RatesScreen({ marketEnabled = false, isOwner = false }: { marketEnabled?: boolean; isOwner?: boolean }) {
  const [rates, setRates] = useState<RateRow[]>([]);
  const [freightRates, setFreightRates] = useState<FreightRow[]>([]);
  const [kindFilter, setKindFilter] = useState<KindFilter>("all");
  const [parties, setParties] = useState<Record<string, Party>>({});
  const [material, setMaterial] = useState("");
  const [includeRejected, setIncludeRejected] = useState(false);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [marketQuote, setMarketQuote] = useState<MarketQuote | null>(null);
  const [marketError, setMarketError] = useState("");
  const [alerts, setAlerts] = useState<Alert[]>([]);
  const [deciding, setDeciding] = useState<Set<string>>(new Set());
  const [decisionNote, setDecisionNote] = useState("");

  useEffect(() => {
    if (!marketEnabled) return;
    const epoch = client.epoch;
    void scoped<MarketQuote>("GET", "/hosted/market")
      .then((quote) => { if (client.isCurrent(epoch)) setMarketQuote(quote); })
      .catch((e) => { if (client.isCurrent(epoch)) setMarketError(`Live market benchmark is unavailable: ${errorText(e)}`); });
  }, [marketEnabled]);

  const load = useCallback(async (mat: string, rejected: boolean) => {
    const epoch = client.epoch;
    const qs = new URLSearchParams({
      include_unconfirmed: "true",
      include_rejected: rejected ? "true" : "false",
    });
    if (mat.trim()) qs.set("material", mat.trim());
    const [rows, freightRows, partyRows] = await Promise.all([
      scoped<RateRow[]>("GET", `/rates?${qs.toString()}`),
      scoped<FreightRow[]>("GET", `/freight-rates?${qs.toString()}`).catch(() => [] as FreightRow[]),
      scoped<Party[]>("GET", "/parties").catch(() => [] as Party[]),
    ]);
    if (!client.isCurrent(epoch)) return;
    void scoped<Alert[]>("GET", "/alerts").then((a) => { if (client.isCurrent(epoch)) setAlerts(a); }).catch(() => {});
    setRates(rows);
    setFreightRates(freightRows);
    setParties(Object.fromEntries(partyRows.map((p) => [p.id, p])));
  }, []);

  useEffect(() => {
    const timer = setTimeout(() => {
      void load(material, includeRejected)
        .catch((e) => setError(errorText(e)))
        .finally(() => setLoading(false));
    }, 0);
    return () => clearTimeout(timer);
    // Reload only on explicit refresh/material change via the form; initial load once.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const live = rates;
  // Compare like with like: awaiting first, then grouped by material, cheapest effective landed first within it.
  const rows = useMemo(() => [...live].sort((a, b) =>
    Number(rateStatus(b) === "awaiting") - Number(rateStatus(a) === "awaiting") ||
    a.material.localeCompare(b.material) || landedKey(a) - landedKey(b)
  ), [live]);
  const freightRowsSorted = useMemo(() => [...freightRates].sort((a, b) => {
    const route = `${a.route_from}→${a.route_to}`.localeCompare(`${b.route_from}→${b.route_to}`);
    const pa = a.per_kg_at_capacity != null ? Number(a.per_kg_at_capacity) : Number.POSITIVE_INFINITY;
    const pb = b.per_kg_at_capacity != null ? Number(b.per_kg_at_capacity) : Number.POSITIVE_INFINITY;
    return route || pa - pb;
  }), [freightRates]);
  const replaced = useMemo(() => replacedRateIds(live), [live]);
  const best = rows.find(
    (r) => rateStatus(r) === "confirmed" && !replaced.has(r.id) && landedKey(r) !== Number.POSITIVE_INFINITY
  );

  const materials = useMemo(
    () => Array.from(new Set(rates.map((r) => r.material))).sort(),
    [rates]
  );

  const decide = async (id: string, confirm: boolean, gstClaimable?: boolean) => {
    setDeciding((current) => new Set(current).add(id));
    setDecisionNote("");
    try {
      await scoped("POST", `/hosted/rates/${encodeURIComponent(id)}/${confirm ? "confirm" : "reject"}`,
        gstClaimable === undefined ? undefined : { gst_claimable: gstClaimable });
      await load(material, includeRejected);
      setDecisionNote(confirm ? "Rate confirmed for costing." : "Rate rejected; it will not be used for costing.");
    } catch (e) { setDecisionNote(`Could not decide rate: ${errorText(e)}`); }
    finally { setDeciding((current) => { const next = new Set(current); next.delete(id); return next; }); }
  };

  // Confirming a NEW supplier rate needs the owner's explicit GST-recoverability choice (the API
  // refuses without it, 422 — recoverability is never assumed). The choice panel below sends it with
  // the confirmation in one request; the treatment is written in the same transaction as the confirm.
  const [confirmingRate, setConfirmingRate] = useState<RateRow | null>(null);
  const confirmWithGst = async (claimable: boolean) => {
    if (!confirmingRate) return;
    const rate = confirmingRate;
    setConfirmingRate(null);
    await decide(rate.id, true, claimable);
  };

  // Guarded GST correction: the owner confirms the change first; the API returns the previous treatment
  // and historical rows are never rewritten silently. Recost enquiries afterwards to apply it in costing.
  const setGstTreatment = async (rate: RateRow, claimable: boolean) => {
    const what = claimable ? "recoverable (excluded from costing rates)" : "not recoverable (included in costing rates)";
    if (!window.confirm(`Mark GST on ${rate.party_name ?? rate.party_id}'s ${rate.material} rate as ${what}? Enquiries recalculated after this will use the new treatment.`)) return;
    setDeciding((current) => new Set(current).add(rate.id));
    setDecisionNote("");
    try {
      await scoped("POST", `/hosted/rates/${encodeURIComponent(rate.id)}/gst-treatment`, { gst_claimable: claimable });
      await load(material, includeRejected);
      setDecisionNote(`GST treatment updated to ${claimable ? "recoverable" : "not recoverable"}. Recalculate affected enquiries to apply it.`);
    } catch (e) { setDecisionNote(`Could not update GST treatment: ${errorText(e)}`); }
    finally { setDeciding((current) => { const next = new Set(current); next.delete(rate.id); return next; }); }
  };

  return (
    <div className="space-y-6">
      <header className="space-y-1.5">
        <p className="h-kicker">Rate book · workspace</p>
        <h1 className="h-title">Rates &amp; comparison</h1>
        <p className="h-subtitle">
          Supplier and transporter quotations exactly as filed, and landed rates calculated by the engine. Only
          owner-confirmed rates are used for costing; unconfirmed, stale and rejected rates are labelled, never silently used.
        </p>
        <div className="flex flex-wrap gap-2 pt-1" role="group" aria-label="Rate kind filter">
          {([["all", "All rates"], ["suppliers", "Suppliers"], ["transporters", "Transporters"]] as const).map(([value, label]) => (
            <button
              key={value}
              type="button"
              className={kindFilter === value ? "h-btn h-btn-primary h-btn-sm" : "h-btn h-btn-outline h-btn-sm"}
              aria-pressed={kindFilter === value}
              onClick={() => setKindFilter(value)}
            >
              {label}
            </button>
          ))}
        </div>
      </header>

      <form
        className="h-card flex flex-wrap items-end gap-3 p-4"
        onSubmit={(e) => {
          e.preventDefault();
          setLoading(true);
          setError("");
          void load(material, includeRejected)
            .catch((err) => setError(errorText(err)))
            .finally(() => setLoading(false));
        }}
      >
        <div className="min-w-48 flex-1">
          <label htmlFor="rate-material" className="h-label">
            Material
          </label>
          <div className="relative">
            <Search className="pointer-events-none absolute left-3 top-1/2 size-4 -translate-y-1/2 text-[var(--h-ink-soft)]" aria-hidden />
            <input
              id="rate-material"
              className="h-input has-icon"
              value={material}
              onChange={(e) => setMaterial(e.target.value)}
              placeholder="e.g. TMT 12mm — empty shows all"
              list="rate-materials"
            />
            <datalist id="rate-materials">
              {materials.map((m) => (
                <option key={m} value={m} />
              ))}
            </datalist>
          </div>
        </div>
        <label className="flex min-h-11 cursor-pointer items-center gap-2 text-sm font-semibold text-[var(--h-navy)]">
          <input
            type="checkbox"
            className="size-4 accent-[var(--h-steel)]"
            checked={includeRejected}
            onChange={(e) => setIncludeRejected(e.target.checked)}
          />
          Include rejected
        </label>
        <button type="submit" className="h-btn h-btn-primary" disabled={loading}>
          {loading ? <Loader2 className="size-4 animate-spin" aria-hidden /> : <RefreshCw className="size-4" aria-hidden />}
          Load rates
        </button>
      </form>
      {error && (
        <p role="alert" className="h-alert flex gap-2">
          <TriangleAlert className="mt-0.5 size-4 shrink-0" aria-hidden />
          <span>{error}</span>
        </p>
      )}
      {decisionNote && <p role="status" className="h-info-note">{decisionNote}</p>}
      {confirmingRate && (
        <section className="h-card space-y-3 border-[var(--h-info-line)] p-4" aria-labelledby="gst-choice-title">
          <h2 id="gst-choice-title" className="text-base font-bold text-[var(--h-navy)]">
            Confirm {confirmingRate.party_name ?? confirmingRate.party_id}&apos;s {confirmingRate.material} rate — is its GST recoverable?
          </h2>
          <p className="h-help">
            Base Rs {confirmingRate.rate_per_kg_ex_gst}/kg{confirmingRate.gst_pct != null ? `, GST ${confirmingRate.gst_pct}% (Rs ${confirmingRate.gst_per_kg ?? "?"}/kg)` : ""}.
            Recoverable GST is excluded from costing rates; GST that is not recoverable is included in them.
            This choice is required to confirm the rate and can be corrected later.
          </p>
          <div className="flex flex-wrap gap-2">
            <button type="button" className="h-btn h-btn-primary h-btn-sm" onClick={() => void confirmWithGst(true)}>
              Confirm — GST recoverable
            </button>
            <button type="button" className="h-btn h-btn-secondary h-btn-sm" onClick={() => void confirmWithGst(false)}>
              Confirm — GST not recoverable
            </button>
            <button type="button" className="h-btn h-btn-ghost h-btn-sm" onClick={() => setConfirmingRate(null)}>
              Cancel
            </button>
          </div>
        </section>
      )}
      {loading && (
        <p role="status" className="h-help flex items-center gap-2">
          <Loader2 className="size-4 animate-spin" aria-hidden /> Loading rates from the workspace…
        </p>
      )}

      {!loading && !error && rows.length === 0 && freightRowsSorted.length === 0 && (
        <div className="h-card border-dashed p-6 text-sm text-[var(--h-ink-soft)]">
          <p className="font-semibold text-[var(--h-navy)]">No rates found</p>
          <p className="mt-1">Ask the AI Agent to read a supplier or transporter message and save the quotation for your confirmation.</p>
        </div>
      )}

      {kindFilter !== "transporters" && rows.length > 0 && (
        <section aria-label="Supplier quotations" className="space-y-3">
          <div className="flex flex-wrap items-baseline justify-between gap-2">
            <h2 className="text-base font-bold text-[var(--h-navy)]">Supplier quotations</h2>
            <p className="h-help">Quoted prices, GST and engine calculated landed costs, grouped by material</p>
          </div>
          <SupplierComparisonList rows={rows} parties={parties} bestId={best?.id ?? null} replacedIds={replaced}
            confirming={deciding} onConfirm={isOwner ? (rate) => setConfirmingRate(rate) : undefined}
            onReject={isOwner ? (rate) => void decide(rate.id, false) : undefined}
            onGstTreatment={isOwner ? (rate, claimable) => void setGstTreatment(rate, claimable) : undefined} />
        </section>
      )}
      {kindFilter !== "suppliers" && freightRowsSorted.length > 0 && (
        <section aria-label="Transporter quotations" className="space-y-3">
          <div className="flex flex-wrap items-baseline justify-between gap-2">
            <h2 className="text-base font-bold text-[var(--h-navy)]">Transporter quotations</h2>
            <p className="h-help">Compared by route; per-kg figures use truck capacity for comparison only</p>
          </div>
          <FreightComparisonList rows={freightRowsSorted} parties={parties}
            confirming={deciding} onConfirm={isOwner ? (rate) => void decide(rate.id, true) : undefined}
            onReject={isOwner ? (rate) => void decide(rate.id, false) : undefined} />
        </section>
      )}
      {marketEnabled && <MarketBenchmarkCard quote={marketQuote} unavailableMessage={marketError} />}
      <AlertsList alerts={alerts} onRefresh={() => {
        const epoch = client.epoch;
        void scoped<Alert[]>("GET", "/alerts")
          .then((rows) => { if (client.isCurrent(epoch)) setAlerts(rows); })
          .catch((e) => setError(errorText(e)));
      }} />
    </div>
  );
}

function AlertsList({ alerts, onRefresh }: { alerts: Alert[]; onRefresh: () => void }) {
  if (alerts.length === 0) return null;
  return (
    <section className="h-card space-y-2 p-4" aria-labelledby="alerts-title">
      <div className="flex items-center justify-between gap-2">
        <h2 id="alerts-title" className="text-sm font-bold text-[var(--h-navy)]">Alerts</h2>
        <button type="button" className="h-btn h-btn-ghost h-btn-sm" onClick={onRefresh}>Refresh</button>
      </div>
      <ul className="space-y-1.5">
        {alerts.map((a) => (
          <li key={a.id} className="h-card-quiet flex items-start gap-2 p-2.5 text-sm">
            <TriangleAlert className="mt-0.5 size-4 shrink-0 text-[var(--h-warn)]" aria-hidden />
            <span>
              <span className="font-semibold">{a.kind === "stale_rate" ? "Stale rate" : a.kind === "price_move" ? "Price move" : a.kind}</span>{" "}
              {a.message} <span className="h-help">· {dateTimeOf(a.created_at)}</span>
            </span>
          </li>
        ))}
      </ul>
    </section>
  );
}
