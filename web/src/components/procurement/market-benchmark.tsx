"use client";
// Reusable market benchmark card. It is purely presentational: callers supply the MarketQuote from GET /market
// (or omit it when unavailable). It never converts currency or units in the browser.
import { Globe } from "lucide-react";
import { dateTimeOf } from "@/lib/format";
import type { MarketQuote } from "@/lib/types";

// CommodityPriceAPI unit codes, in words (display only).
const UNIT_WORD: Record<string, string> = {
  t: "short ton",
  T: "tonne",
  MT: "tonne",
  kg: "kg",
  lb: "lb",
  Lbs: "lb",
};

export function MarketBenchmarkCard({
  quote,
  unavailableMessage = null,
}: {
  quote?: MarketQuote | null;
  unavailableMessage?: string | null;
}) {
  if (!quote) {
    if (!unavailableMessage) return null;
    return <p className="h-info-note">{unavailableMessage}</p>;
  }
  return (
    <article className="h-card border-[var(--h-info-line)] bg-[var(--h-info-bg)]/70 p-4" aria-label="Market benchmark">
      <div className="flex flex-wrap items-center gap-2">
        <span className="h-badge h-badge-info">
          <Globe aria-hidden /> Market benchmark
        </span>
        <span className="h-kicker">International reference, not a supplier quote</span>
      </div>
      <div className="mt-3 flex flex-wrap items-baseline gap-x-3 gap-y-1">
        <span className="text-lg font-bold text-[var(--h-navy)]">{quote.symbol}</span>
        <span className="h-tabular text-2xl font-bold text-[var(--h-navy)]">
          {quote.currency} {quote.rate}
        </span>
        <span className="text-sm text-[var(--h-ink-soft)]">per {UNIT_WORD[quote.unit] ?? quote.unit}</span>
        <span className="h-tabular text-base font-semibold text-[var(--h-navy)]">
          {quote.rs_per_kg != null ? (
            <> = Rs {quote.rs_per_kg}/kg</>
          ) : (
            <span className="text-sm font-normal text-[var(--h-ink-soft)]" title={quote.not_converted}>
              (not converted to Rs/kg)
            </span>
          )}
        </span>
      </div>
      <p className="h-help mt-2">
        Source: {quote.source} · as of {dateTimeOf(quote.as_of)}
      </p>
      {quote.note && <p className="h-help mt-1">{quote.note}</p>}
      {quote.rs_per_kg == null && quote.not_converted && (
        <p className="h-help mt-1">{quote.not_converted}</p>
      )}
    </article>
  );
}
