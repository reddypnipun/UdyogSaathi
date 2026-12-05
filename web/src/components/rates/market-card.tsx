"use client";
import { useEffect, useState } from "react";
import { Globe } from "lucide-react";
import { Card, CardContent } from "@/components/ui/card";
import { ApiError, api } from "@/lib/api";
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

// "Market benchmark" card (GET /market). Owner-side only: an international benchmark, never a supplier quote.
// Hidden when the API says the benchmark is unavailable (503), or the route is not there yet (404).
export function MarketCard() {
  const [quote, setQuote] = useState<MarketQuote | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let alive = true;
    const load = () =>
      api
        .get<MarketQuote>("/market")
        .then((q) => {
          if (!alive) return;
          setQuote(q);
          setError(null);
        })
        .catch((e) => {
          if (!alive) return;
          setQuote(null);
          const hide = e instanceof ApiError && (e.status === 503 || e.status === 404);
          setError(hide ? null : e instanceof Error ? e.message : String(e));
        });
    load();
    const t = setInterval(load, 60_000); // the API caches prices for 10 min; once a minute is plenty
    return () => {
      alive = false;
      clearInterval(t);
    };
  }, []);

  if (error) return <p className="text-sm text-muted-foreground">Market benchmark not available: {error}</p>;
  if (!quote) return null;

  return (
    <Card className="gap-2 py-4 max-w-xl border-sky-200 bg-sky-50/60">
      <CardContent className="flex flex-col gap-1">
        <div className="flex items-center gap-2 text-sm font-semibold text-sky-900">
          <Globe className="size-4" /> Market benchmark
        </div>
        <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1">
          <span className="text-lg font-semibold">{quote.symbol}</span>
          <span className="text-2xl font-bold tabular-nums">
            {quote.currency} {quote.rate}
          </span>
          <span className="text-muted-foreground">per {UNIT_WORD[quote.unit] ?? quote.unit}</span>
          <span className="text-lg tabular-nums">
            {quote.rs_per_kg != null ? (
              <>
                = <b>Rs {quote.rs_per_kg}/kg</b>
              </>
            ) : (
              <span className="text-base text-muted-foreground" title={quote.not_converted}>
                (not converted to Rs/kg)
              </span>
            )}
          </span>
        </div>
        <div className="text-sm text-muted-foreground">
          International benchmark, not a supplier quote · {quote.source} · {dateTimeOf(quote.as_of)}
        </div>
      </CardContent>
    </Card>
  );
}
