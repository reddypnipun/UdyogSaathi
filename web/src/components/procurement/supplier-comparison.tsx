"use client";
// Reusable supplier comparison cards. Values are quoted/landed figures from the API/engine (or web/mock fixtures);
// nothing here performs costing or landed-cost maths.
import { Ban, CheckCircle2, Clock, Hand, Loader2, MapPin, Trophy } from "lucide-react";
import { dateOf } from "@/lib/format";
import { basisLabel, rateStatus, type RateStatus } from "@/lib/procurement";
import type { Party, RateRow } from "@/lib/types";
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
}

export function SupplierComparisonCard({
  rate,
  party,
  best = false,
  replaced = false,
  confirming = false,
  onConfirm,
  onReject,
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
            <span className="h-kicker">Landed rate</span>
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
            Engine result from the quoted rate, basis, freight and loading inputs.
          </p>
        </div>
      </div>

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
  replacedIds,
  confirming,
  onConfirm,
  onReject,
}: {
  rows: RateRow[];
  parties: Record<string, Party>;
  bestId?: string | null;
  replacedIds?: Set<string>;
  confirming?: Set<string>;
  onConfirm?: (rate: RateRow) => void;
  onReject?: (rate: RateRow) => void;
}) {
  return (
    <div className="grid gap-3 md:grid-cols-2">
      {rows.map((rate) => (
        <SupplierComparisonCard
          key={rate.id}
          rate={rate}
          party={parties[rate.party_id] ?? null}
          best={rate.id === bestId}
          replaced={replacedIds?.has(rate.id) ?? false}
          confirming={confirming?.has(rate.id) ?? false}
          onConfirm={onConfirm}
          onReject={onReject}
        />
      ))}
    </div>
  );
}
