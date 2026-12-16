"use client";
// Reusable supplier comparison cards. Values are quoted/landed figures from the API/engine (or web/mock fixtures);
// nothing here performs costing or landed-cost maths.
import { Ban, CheckCircle2, Clock, Hand, Loader2, MapPin, Trophy, Truck } from "lucide-react";
import { dateOf } from "@/lib/format";
import { basisLabel, rateStatus, type RateStatus } from "@/lib/procurement";
import type { FreightRow, Party, RateRow } from "@/lib/types";
import { cn } from "@/lib/utils";

const STATUS: Record<RateStatus, { label: string; icon: typeof CheckCircle2; badge: string }> = {
  confirmed: { label: "Confirmed by owner", icon: CheckCircle2, badge: "h-badge-good" },
  awaiting: { label: "Awaiting owner OK", icon: Hand, badge: "h-badge-warn" },
  stale: { label: "Stale", icon: Clock, badge: "h-badge-neutral" },
  rejected: { label: "Rejected", icon: Ban, badge: "h-badge-bad" },
};

export interface SupplierComparisonCardProps {
  rate: RateRow;
  party?: Party | null;
  best?: boolean;
  replaced?: boolean;
  confirming?: boolean;
  onConfirm?: (rate: RateRow) => void;
  onReject?: (rate: RateRow) => void;
  /** Owner GST-treatment correction (guarded): called only after the parent confirms the change. */
  onGstTreatment?: (rate: RateRow, claimable: boolean) => void;
}

export function SupplierComparisonCard({
  rate,
  party,
  best = false,
  replaced = false,
  confirming = false,
  onConfirm,
  onReject,
  onGstTreatment,
}: SupplierComparisonCardProps) {
  const status = rateStatus(rate);
  const view = STATUS[status];
  const Icon = view.icon;
  const name = rate.party_name ?? party?.name ?? rate.party_id;
  const city = party?.city ?? null;
  const reliability =
    rate.reliability !== undefined ? rate.reliability : party?.reliability ?? (party?.is_new ? null : undefined);
  const inactive = status === "stale" || status === "rejected" || replaced;

  return (
    <article
      className={cn(
        "h-card flex h-full flex-col gap-4 p-4 sm:p-5",
        best && "border-[var(--h-info-line)] ring-1 ring-[var(--h-steel)]/15",
        inactive && "bg-[var(--h-paper-muted)]"
      )}
      aria-label={`Supplier rate from ${name}`}
    >
      <header className="flex flex-wrap items-start justify-between gap-2">
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-2">
            <h3 className="text-[1.05rem] font-bold leading-tight text-[var(--h-navy)]">{name}</h3>
            {best && (
              <span className="h-badge h-badge-brass">
                <Trophy /> Best landed
              </span>
            )}
          </div>
          <p className="mt-1 flex flex-wrap items-center gap-x-2 gap-y-1 text-xs text-[var(--h-ink-soft)]">
            <span className="inline-flex items-center gap-1">
              <MapPin className="size-3.5" aria-hidden /> {city ?? "City not given"}
            </span>
            <span aria-hidden>·</span>
            <span>{rate.material}</span>
          </p>
        </div>
        <span className={cn("h-badge", view.badge)}>
          <Icon aria-hidden /> {view.label}
        </span>
      </header>

      <div className="grid gap-3 sm:grid-cols-2">
        <div className="h-card-quiet p-3">
          <div className="flex flex-wrap items-center justify-between gap-1">
            <span className="h-kicker">Quoted rate</span>
            <span className="h-badge h-badge-neutral">Supplier quote</span>
          </div>
          <div className="h-tabular mt-2 text-2xl font-bold text-[var(--h-navy)]">
            Rs {rate.rate_per_kg_ex_gst}
            <span className="ml-1 text-sm font-medium text-[var(--h-ink-soft)]">/kg ex GST</span>
          </div>
          <p className="mt-1 text-xs text-[var(--h-ink-soft)]">
            As quoted or read from the supplier&apos;s message. Unit: kg.
          </p>
        </div>
        <div className="h-card-quiet border-[var(--h-info-line)] bg-[var(--h-info-bg)]/70 p-3">
          <div className="flex flex-wrap items-center justify-between gap-1">
            <span className="h-kicker">Effective costing rate</span>
            <span className="h-badge h-badge-info">Calculated by engine</span>
          </div>
          <div className="h-tabular mt-2 text-2xl font-bold text-[var(--h-navy)]">
            {rate.landed_per_kg ? (
              <>
                Rs {rate.landed_per_kg}
                <span className="ml-1 text-sm font-medium text-[var(--h-ink-soft)]">/kg</span>
              </>
            ) : (
              <span className="text-base font-semibold text-[var(--h-ink-soft)]">Not given</span>
            )}
          </div>
          <p className="mt-1 text-xs text-[var(--h-ink-soft)]">
            What costing uses: the landed rate, with GST included only when the owner says it is not recoverable.
          </p>
        </div>
      </div>

      {rate.gst_pct != null && (
        <dl className="grid grid-cols-2 gap-x-4 gap-y-2 rounded-lg border border-dashed border-[var(--h-line)] p-3 text-sm sm:grid-cols-4">
          <div>
            <dt className="h-kicker">Base rate ex GST</dt>
            <dd className="h-tabular mt-0.5 font-medium">Rs {rate.rate_per_kg_ex_gst}/kg</dd>
          </div>
          <div>
            <dt className="h-kicker">GST {rate.gst_pct}%</dt>
            <dd className="h-tabular mt-0.5 font-medium">{rate.gst_per_kg ? `Rs ${rate.gst_per_kg}/kg` : "Percentage not given"}</dd>
          </div>
          <div>
            <dt className="h-kicker">Gross landed (incl GST)</dt>
            <dd className="h-tabular mt-0.5 font-medium">{rate.gross_landed_per_kg ? `Rs ${rate.gross_landed_per_kg}/kg` : "Not given"}</dd>
          </div>
          <div>
            <dt className="h-kicker">Freight in this rate</dt>
            <dd className="h-tabular mt-0.5 font-medium">
              {rate.basis === "delivered" ? "Delivered — none added" : rate.freight_per_kg_applied ? `Rs ${rate.freight_per_kg_applied}/kg` : "Depends on the order"}
            </dd>
          </div>
          <div className="col-span-full flex flex-wrap items-center gap-2">
            <span className="text-xs text-[var(--h-ink-soft)]">
              GST treatment: {rate.gst_claimable === false ? "not recoverable — included in costing" : "recoverable — excluded from costing"}
              {rate.gst_claimable === undefined ? " (default until the owner sets it)" : ""}
            </span>
            {onGstTreatment && status !== "rejected" && (
              <button
                type="button"
                className="h-btn h-btn-secondary h-btn-sm"
                disabled={confirming}
                onClick={() => onGstTreatment(rate, rate.gst_claimable === false)}
              >
                {rate.gst_claimable === false ? "Mark GST recoverable" : "Mark GST not recoverable"}
              </button>
            )}
          </div>
        </dl>
      )}

      <dl className="grid grid-cols-2 gap-x-4 gap-y-2 text-sm sm:grid-cols-4">
        <div>
          <dt className="h-kicker">Basis</dt>
          <dd className="mt-0.5 font-medium">{basisLabel(rate.basis)}</dd>
        </div>
        <div>
          <dt className="h-kicker">Valid until</dt>
          <dd className="mt-0.5 font-medium">{dateOf(rate.valid_until)}</dd>
        </div>
        <div>
          <dt className="h-kicker">Source</dt>
          <dd className="mt-0.5 font-medium">Supplier rate</dd>
        </div>
        <div>
          <dt className="h-kicker">Reliability</dt>
          <dd className="mt-0.5 font-medium">
            {reliability == null ? (
              <span className="text-[var(--h-ink-soft)]">
                {party?.is_new ? "New supplier, no data" : "Not available"}
              </span>
            ) : (
              <span className="h-tabular">{reliability}</span>
            )}
          </dd>
        </div>
      </dl>

      {(replaced || status === "awaiting") && (
        <div className="mt-auto flex flex-wrap items-center justify-between gap-2 border-t border-dashed border-[var(--h-line)] pt-3">
          <p className="text-xs text-[var(--h-ink-soft)]">
            {replaced
              ? "Older quote, replaced by a newer one."
              : "The owner has not confirmed this rate yet; it is not used in costing until confirmed."}
          </p>
          {status === "awaiting" && onConfirm && (
            <div className="flex flex-wrap gap-2"><button
              type="button"
              className="h-btn h-btn-primary h-btn-sm"
              disabled={confirming}
              onClick={() => onConfirm(rate)}
            >
              {confirming ? <Loader2 className="size-4 animate-spin" aria-hidden /> : <CheckCircle2 aria-hidden />}
              Confirm rate
            </button>
            {onReject && <button type="button" className="h-btn h-btn-secondary h-btn-sm" disabled={confirming}
              onClick={() => onReject(rate)}>Reject</button>}</div>
          )}
        </div>
      )}
    </article>
  );
}

export function SupplierComparisonList({
  rows,
  parties,
  bestId = null,
  bestIds,
  replacedIds,
  confirming,
  onConfirm,
  onReject,
  onGstTreatment,
}: {
  rows: RateRow[];
  parties: Record<string, Party>;
  bestId?: string | null;
  bestIds?: Set<string>;
  replacedIds?: Set<string>;
  confirming?: Set<string>;
  onConfirm?: (rate: RateRow) => void;
  onReject?: (rate: RateRow) => void;
  onGstTreatment?: (rate: RateRow, claimable: boolean) => void;
}) {
  return (
    <div className="grid gap-3 md:grid-cols-2">
      {rows.map((rate) => (
        <SupplierComparisonCard
          key={rate.id}
          rate={rate}
          party={parties[rate.party_id] ?? null}
          best={bestIds?.has(rate.id) ?? rate.id === bestId}
          replaced={replacedIds?.has(rate.id) ?? false}
          confirming={confirming?.has(rate.id) ?? false}
          onConfirm={onConfirm}
          onReject={onReject}
          onGstTreatment={onGstTreatment}
        />
      ))}
    </div>
  );
}

function freightStatus(f: FreightRow): RateStatus {
  if (f.rejected_by_owner) return "rejected";
  if (f.confirmed_by_owner && f.stale) return "stale";
  return f.confirmed_by_owner ? "confirmed" : "awaiting";
}

/** One transporter quotation: route, all-in trip cost, capacity and extras as stored. The per-kg figure
 *  divides by CAPACITY and is labelled so: an actual shipment's per-kg freight uses its real load. */
export function FreightComparisonCard({
  freight,
  party,
  confirming = false,
  onConfirm,
  onReject,
}: {
  freight: FreightRow;
  party?: Party | null;
  confirming?: boolean;
  onConfirm?: (rate: FreightRow) => void;
  onReject?: (rate: FreightRow) => void;
}) {
  const status = freightStatus(freight);
  const view = STATUS[status];
  const Icon = view.icon;
  const name = freight.party_name ?? party?.name ?? freight.party_id;
  return (
    <article className="h-card flex h-full flex-col gap-4 p-4 sm:p-5" aria-label={`Transporter quotation from ${name}`}>
      <header className="flex flex-wrap items-start justify-between gap-2">
        <div className="min-w-0">
          <h3 className="text-[1.05rem] font-bold leading-tight text-[var(--h-navy)]">{name}</h3>
          <p className="mt-1 flex flex-wrap items-center gap-x-2 gap-y-1 text-xs text-[var(--h-ink-soft)]">
            <Truck className="size-3.5" aria-hidden />
            <span>{freight.route_from} → {freight.route_to}</span>
            <span aria-hidden>·</span>
            <span>{freight.is_verbal ? "Verbal quote" : "Written quote"}</span>
          </p>
        </div>
        <span className={cnBadge(view.badge)}>
          <Icon aria-hidden /> {view.label}
        </span>
      </header>
      <div className="grid gap-3 sm:grid-cols-2">
        <div className="h-card-quiet p-3">
          <div className="h-kicker">All-in trip cost</div>
          <div className="h-tabular mt-2 text-2xl font-bold text-[var(--h-navy)]">
            {freight.total_trip_cost ? <>Rs {freight.total_trip_cost}<span className="ml-1 text-sm font-medium text-[var(--h-ink-soft)]">/trip</span></> : "Not given"}
          </div>
          <p className="mt-1 text-xs text-[var(--h-ink-soft)]">
            Trip Rs {freight.trip_rate} + additional charges Rs {freight.additional_charges ?? "0"} (loading {freight.loading}, unloading {freight.unloading}, waiting {freight.waiting}).
          </p>
        </div>
        <div className="h-card-quiet p-3">
          <div className="h-kicker">At full capacity only</div>
          <div className="h-tabular mt-2 text-xl font-bold text-[var(--h-navy)]">
            {freight.per_kg_at_capacity ? <>Rs {freight.per_kg_at_capacity}<span className="ml-1 text-sm font-medium text-[var(--h-ink-soft)]">/kg</span></> : "Not given"}
          </div>
          <p className="mt-1 text-xs text-[var(--h-ink-soft)]">
            Trip cost ÷ capacity ({freight.capacity_kg} kg), for comparing trucks. A real shipment pays the trip cost for its actual load.
          </p>
        </div>
      </div>
      <dl className="grid grid-cols-2 gap-x-4 gap-y-2 text-sm sm:grid-cols-3">
        <div>
          <dt className="h-kicker">Truck capacity</dt>
          <dd className="h-tabular mt-0.5 font-medium">{freight.capacity_kg} kg</dd>
        </div>
        <div>
          <dt className="h-kicker">Valid until</dt>
          <dd className="mt-0.5 font-medium">{dateOf(freight.valid_until)}</dd>
        </div>
        <div>
          <dt className="h-kicker">Confirmation</dt>
          <dd className="mt-0.5 font-medium">{freight.confirmed_by_owner ? "Confirmed by owner" : freight.rejected_by_owner ? "Rejected by owner" : "Awaiting owner OK"}</dd>
        </div>
      </dl>
      {status === "awaiting" && (onConfirm || onReject) && (
        <div className="mt-auto flex flex-wrap items-center justify-between gap-2 border-t border-dashed border-[var(--h-line)] pt-3">
          <p className="text-xs text-[var(--h-ink-soft)]">Not used in costing until you confirm it.</p>
          <div className="flex flex-wrap gap-2">
            {onConfirm && (
              <button type="button" className="h-btn h-btn-primary h-btn-sm" disabled={confirming} onClick={() => onConfirm(freight)}>
                {confirming ? <Loader2 className="size-4 animate-spin" aria-hidden /> : <CheckCircle2 aria-hidden />} Confirm rate
              </button>
            )}
            {onReject && (
              <button type="button" className="h-btn h-btn-secondary h-btn-sm" disabled={confirming} onClick={() => onReject(freight)}>Reject</button>
            )}
          </div>
        </div>
      )}
    </article>
  );
}

function cnBadge(badge: string): string {
  return `h-badge ${badge}`;
}

export function FreightComparisonList({
  rows,
  parties,
  confirming,
  onConfirm,
  onReject,
}: {
  rows: FreightRow[];
  parties: Record<string, Party>;
  confirming?: Set<string>;
  onConfirm?: (rate: FreightRow) => void;
  onReject?: (rate: FreightRow) => void;
}) {
  return (
    <div className="grid gap-3 md:grid-cols-2">
      {rows.map((f) => (
        <FreightComparisonCard
          key={f.id}
          freight={f}
          party={parties[f.party_id] ?? null}
          confirming={confirming?.has(f.id) ?? false}
          onConfirm={onConfirm}
          onReject={onReject}
        />
      ))}
    </div>
  );
}
