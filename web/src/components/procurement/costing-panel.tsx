"use client";
// Reusable owner-only costing and profitability panel. Every rupee, margin and traffic light comes from the
// stored EnquiryResult / PricePoint returned by the engine; the browser only formats and lays them out.
import { Calculator, Lock, TriangleAlert } from "lucide-react";
import { BreakdownBar } from "@/components/enquiries/breakdown-bar";
import { pct, rs } from "@/components/enquiries/fmt";
import { LightPill } from "@/components/enquiries/light";
import type { EnquiryResult, PricePoint } from "@/lib/types";

const POINT_LABEL: Record<PricePoint["name"], string> = {
  floor: "Floor (walk-away)",
  suggested: "Suggested",
  stretch: "Stretch",
  buyer: "Buyer's price",
};

export function OwnerOnlyBadge({ label = "Owner only" }: { label?: string }) {
  return (
    <span className="h-badge h-badge-navy">
      <Lock aria-hidden /> {label}
    </span>
  );
}

function displayPrice(value: string | null | undefined): string {
  // Same display convention as the existing enquiries pages; no calculation.
  return value ? (value.startsWith("Rs ") ? value : rs(value)) : "not given";
}

export function CostingPanel({
  result,
  activePoint = null,
  supplierName,
  onPick,
  showOwnerPricing = true,
}: {
  result: EnquiryResult;
  activePoint?: PricePoint | null;
  supplierName?: (id?: string | null) => string | null;
  onPick?: (price: string) => void;
  /** False for non-owner hosted members: floor/walk-away is owner-only sensitive pricing, hidden even if returned. */
  showOwnerPricing?: boolean;
}) {
  const bestSupplier = supplierName?.(result.best_supplier_id) ?? result.best_supplier_id ?? null;

  return (
    <section className="h-card space-y-5 p-4 sm:p-5" aria-label="Costing and profitability">
      <header className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <p className="h-kicker">{showOwnerPricing ? "Engine output · owner view" : "Engine output"}</p>
          <h3 className="mt-1 text-xl font-bold tracking-[-0.02em] text-[var(--h-navy)]">
            Costing &amp; profitability
          </h3>
          <p className="h-help mt-1">
            Every cost, margin and light below comes from the engine. It is not calculated in this browser.
          </p>
        </div>
        <span className="h-badge h-badge-info">
          <Calculator aria-hidden /> Calculated values
        </span>
      </header>

      <div className="grid gap-3 sm:grid-cols-3">
        <div className="h-card-quiet p-3">
          <div className="h-kicker">Expected cost</div>
          <div className="h-tabular mt-1 text-xl font-bold text-[var(--h-navy)]">{rs(result.expected_cost)}</div>
          <p className="h-help mt-1">Calculated by engine per piece.</p>
        </div>
        <div className="h-card-quiet p-3">
          <div className="h-kicker">Worst-case cost</div>
          <div className="h-tabular mt-1 text-xl font-bold text-[var(--h-navy)]">{rs(result.worst_cost)}</div>
          <p className="h-help mt-1">Used for the profitability light.</p>
        </div>
        {showOwnerPricing && (
          <div className="h-card-quiet border-dashed border-[var(--h-line-strong)] p-3">
            <div className="flex items-center justify-between gap-2">
              <div className="h-kicker">Walk-away</div>
              <OwnerOnlyBadge />
            </div>
            <div className="h-tabular mt-1 text-xl font-bold text-[var(--h-navy)]">{rs(result.walk_away)}</div>
            <p className="h-help mt-1">Sensitive owner price. Never include on a buyer quote.</p>
          </div>
        )}
      </div>

      <div>
        <h4 className="text-sm font-bold text-[var(--h-navy)]">Cost breakdown per piece</h4>
        <div className="mt-2">
          <BreakdownBar lines={result.breakdown} />
        </div>
        {bestSupplier && <p className="h-help mt-2">Best supplier from the engine: {bestSupplier}.</p>}
      </div>

      <div>
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h4 className="text-sm font-bold text-[var(--h-navy)]">Price points &amp; profitability</h4>
          <span className="h-help">Buyer price does not expose the floor or margin.</span>
        </div>
        <div className="mt-2 grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
          {result.price_points.filter((point) => showOwnerPricing || point.name !== "floor").map((point) => {
            const owner = point.name === "floor";
            const content = (
              <>
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <span className="h-kicker">{POINT_LABEL[point.name] ?? point.name}</span>
                  {owner && <OwnerOnlyBadge />}
                </div>
                <div className="h-tabular mt-1.5 text-xl font-bold text-[var(--h-navy)]">
                  {displayPrice(point.price)}
                </div>
                <div className="h-tabular mt-1 text-xs text-[var(--h-ink-soft)]">
                  Profit {displayPrice(point.profit_per_piece)} / piece · Margin {pct(point.margin_pct)}
                </div>
                <div className="mt-2">
                  <LightPill light={point.light} />
                </div>
              </>
            );
            const className =
              "h-card-quiet block w-full p-3 text-left " + (owner ? "border-dashed border-[var(--h-line-strong)]" : "");
            return onPick ? (
              <button
                key={point.name}
                type="button"
                className={className + " transition-colors hover:bg-[var(--h-paper-muted)]"}
                onClick={() => onPick(point.price)}
              >
                {content}
              </button>
            ) : (
              <div key={point.name} className={className}>
                {content}
              </div>
            );
          })}
        </div>
      </div>

      {activePoint && (
        <div className="h-card-quiet flex flex-wrap items-center justify-between gap-3 p-3">
          <div>
            <div className="h-kicker">At the selected price</div>
            <div className="mt-1 flex flex-wrap items-baseline gap-2">
              <span className="h-tabular text-lg font-bold text-[var(--h-navy)]">
                {displayPrice(activePoint.price)}
              </span>
              <span className="h-tabular text-sm text-[var(--h-ink-soft)]">
                Profit {displayPrice(activePoint.profit_per_piece)} / piece · Margin {pct(activePoint.margin_pct)}
              </span>
            </div>
          </div>
          <LightPill light={activePoint.light} />
        </div>
      )}

      {(result.warnings.length > 0 || result.stale_rate_ids.length > 0) && (
        <div className="h-notice flex gap-2">
          <TriangleAlert className="mt-0.5 size-4 shrink-0" aria-hidden />
          <div>
            <div className="font-bold">Some rates were left out</div>
            {result.warnings.length === 0 ? (
              <p className="mt-0.5">Stale rates were excluded from this costing. Ask the supplier for a fresh rate.</p>
            ) : (
              <ul className="mt-1 list-disc space-y-0.5 pl-4">
                {result.warnings.map((warning) => (
                  <li key={warning}>{warning}</li>
                ))}
              </ul>
            )}
          </div>
        </div>
      )}

      {(result.reasons.length > 0 || result.options.length > 0) && (
        <div className="grid gap-4 border-t border-dashed border-[var(--h-line)] pt-4 sm:grid-cols-2">
          <div>
            <h4 className="text-sm font-bold text-[var(--h-navy)]">Reasons from the engine</h4>
            {result.reasons.length === 0 ? (
              <p className="h-help mt-1">No concerns listed.</p>
            ) : (
              <ul className="mt-1 list-disc space-y-1 pl-4 text-sm text-[var(--h-ink-soft)]">
                {result.reasons.map((reason) => (
                  <li key={reason}>{reason}</li>
                ))}
              </ul>
            )}
          </div>
          <div>
            <h4 className="text-sm font-bold text-[var(--h-navy)]">Options</h4>
            {result.options.length === 0 ? (
              <p className="h-help mt-1">No options listed.</p>
            ) : (
              <ul className="mt-1 list-disc space-y-1 pl-4 text-sm text-[var(--h-ink-soft)]">
                {result.options.map((option) => (
                  <li key={option}>{option}</li>
                ))}
              </ul>
            )}
          </div>
        </div>
      )}
    </section>
  );
}
