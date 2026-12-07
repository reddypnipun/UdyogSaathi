"use client";
import Link from "next/link";
import { useEffect, useRef, useState } from "react";
import { ArrowLeft, Clock, SearchX, TriangleAlert } from "lucide-react";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { ErrorNote, Loading } from "@/components/state";
import { ApiError, api } from "@/lib/api";
import { DELIVERY } from "@/lib/delivery";
import type { EnquiryResult, Party, PricePoint, QuoteRow } from "@/lib/types";
import { usePoll } from "@/lib/use-poll";
import { BreakdownBar } from "./breakdown-bar";
import { rs } from "./fmt";
import { LightCard } from "./light-card";
import { PriceChips } from "./price-chips";
import { PriceSlider } from "./price-slider";

const DEBOUNCE_MS = 200;

export function CostingView({ id }: { id: string }) {
  // GET /result: 409 = the enquiry exists but is not costed yet (checked every 2 s), 404 = no such enquiry (stop).
  // Once costed it is still checked every 5 s: a settings change re-costs every enquiry (T3.5) and the stored
  // result (floor, suggested, stretch, costs) changes with it. The last good result stays on screen if a check fails.
  const [state, setState] = useState<"waiting" | "costed" | "unknown">("waiting");
  const res = usePoll(
    async () => {
      try {
        const r = await api.get<EnquiryResult>(`/enquiries/${encodeURIComponent(id)}/result`);
        if (r.enquiry_id === id) setState("costed");
        return r;
      } catch (e) {
        if (e instanceof ApiError && e.status === 409) return undefined; // not costed yet
        if (e instanceof ApiError && e.status === 404) setState("unknown");
        throw e;
      }
    },
    state === "costed" ? 5000 : 2000,
    state !== "unknown",
    id
  );
  const result = res.data && res.data.enquiry_id === id ? res.data : undefined;
  // This enquiry's quotes and what happened to them (GET /quotes, T3.4), so "approved" is never read as "sent".
  const quotes = usePoll(
    async () => (await api.get<QuoteRow[]>("/quotes")).filter((q) => q.enquiry_id === id),
    5000,
    state === "costed",
    id
  );

  const [suppliers, setSuppliers] = useState<Record<string, string>>({});
  useEffect(() => {
    api
      .get<Party[]>("/parties")
      .then((ps) => setSuppliers(Object.fromEntries(ps.map((p) => [p.id, p.name]))))
      .catch(() => {});
  }, []);

  if (state === "unknown") {
    return (
      <Shell id={id}>
        <div className="flex items-start gap-3 rounded-lg border border-slate-300 bg-slate-50 px-4 py-4 text-slate-900">
          <SearchX className="size-6 shrink-0" />
          <div>
            <div className="text-lg font-semibold">No such enquiry</div>
            <div>
              There is no enquiry {id}. Check the link, or start one on{" "}
              <Link className="underline" href="/enquiries">
                Enquiries
              </Link>
              .
            </div>
          </div>
        </div>
      </Shell>
    );
  }
  if (!result) {
    return (
      <Shell id={id}>
        {res.error ? <ErrorNote message={res.error} /> : null}
        {res.loading ? (
          <Loading label="Loading the costing" />
        ) : (
          <div className="flex items-start gap-3 rounded-lg border border-sky-300 bg-sky-50 px-4 py-4 text-sky-900">
            <Clock className="size-6 shrink-0" />
            <div>
              <div className="text-lg font-semibold">Not costed yet</div>
              <div>
                The agent is still working on this enquiry. This page checks again every 2 seconds. You can follow it on{" "}
                <Link className="underline" href="/activity">
                  Agent activity
                </Link>
                .
              </div>
            </div>
          </div>
        )}
      </Shell>
    );
  }
  return (
    <Shell id={id}>
      {res.error && <ErrorNote message={`Not refreshed, showing the last costing: ${res.error}`} />}
      <Costing result={result} supplierName={(sid) => (sid ? suppliers[sid] ?? sid : null)} />
      <QuoteStates quotes={quotes.data} error={quotes.error} />
    </Shell>
  );
}

const QUOTE_WORDS: Record<QuoteRow["status"], string> = {
  draft: "Draft",
  pending_approval: "Waiting for your approval",
  approved: "Approved",
  sent: "Sent: WhatsApp accepted it",
  rejected: "Rejected",
  expired: "Expired before a decision",
};

function QuoteStates({ quotes, error }: { quotes?: QuoteRow[]; error: string | null }) {
  if (error) return <ErrorNote message={`Could not load this enquiry's quotes: ${error}`} />;
  if (!quotes || quotes.length === 0) return null;
  return (
    <Card>
      <CardHeader>
        <CardTitle className="text-lg">Quotes for this enquiry</CardTitle>
      </CardHeader>
      <CardContent>
        <ul className="space-y-1.5">
          {quotes.map((q) => (
            <li key={q.id} className="text-base">
              <span className="font-semibold">{q.id}</span>: {rs(q.price_per_piece)} a piece, valid until {q.valid_until}.{" "}
              {QUOTE_WORDS[q.status] ?? q.status}
              {q.delivery_status ? ` · ${DELIVERY[q.delivery_status]?.label ?? q.delivery_status}` : ""}
            </li>
          ))}
        </ul>
      </CardContent>
    </Card>
  );
}

function Shell({ id, children }: { id: string; children: React.ReactNode }) {
  return (
    <div className="max-w-5xl space-y-5">
      <Link href="/enquiries" className="inline-flex items-center gap-1 text-sm text-muted-foreground hover:underline">
        <ArrowLeft className="size-4" /> Enquiries
      </Link>
      <h1 className="text-3xl font-bold">Costing for enquiry {id}</h1>
      {children}
    </div>
  );
}

function Costing({ result, supplierName }: { result: EnquiryResult; supplierName: (id?: string | null) => string | null }) {
  const byName = (n: PricePoint["name"]) => result.price_points.find((p) => p.name === n);
  const buyer = byName("buyer");
  const floor = byName("floor");
  const stretch = byName("stretch");
  const start = buyer?.price ?? byName("suggested")?.price ?? result.walk_away;

  const [price, setPrice] = useState(start);
  // The last answer from the API and the price it was for; "busy" while the slider is ahead of it.
  const [answer, setAnswer] = useState<{ price: string; version: string; point: PricePoint | null; error: string | null } | null>(null);
  const seq = useRef(0);

  // What the price check depends on besides the price: the stored costing. When a settings change re-costs the
  // enquiry, this changes and the light is asked for again (the API's price_check reads the stored result and the
  // current settings). Comparison only, no maths.
  const version = JSON.stringify([result.worst_cost, result.walk_away, result.price_points]);

  // Debounced call to the engine through the API (200 ms). No maths in the browser.
  useEffect(() => {
    const mine = ++seq.current;
    const t = setTimeout(async () => {
      try {
        const p = await api.get<PricePoint>(
          `/enquiries/${encodeURIComponent(result.enquiry_id)}/price?p=${encodeURIComponent(price)}`
        );
        // ignore answers a newer price or a newer costing replaced
        if (mine === seq.current) setAnswer({ price, version, point: p, error: null });
      } catch (e) {
        // A failed check shows no light at all: never the previous price's light next to the new price.
        if (mine === seq.current) setAnswer({ price, version, point: null, error: e instanceof Error ? e.message : String(e) });
      }
    }, DEBOUNCE_MS);
    return () => clearTimeout(t);
  }, [price, result.enquiry_id, version]);

  const fresh = answer?.price === price && answer?.version === version;
  const point = answer?.point ?? null;
  const busy = !fresh;
  const error = fresh ? answer.error : null;

  const atBuyer = buyer && Number(price) === Number(buyer.price);
  // Label the light card by the price the API answered for, so the label and the numbers always match
  // (while a new slider value is being checked, the card keeps the last answer and shows a spinner).
  const pointAtBuyer = point && buyer && Number(point.price) === Number(buyer.price);
  const best = supplierName(result.best_supplier_id);

  return (
    <div className="space-y-5">
      {error ? (
        <ErrorNote message={`Could not check ${rs(price)}: ${error}`} />
      ) : (
        <LightCard
          point={point}
          busy={busy}
          label={
            !point ? "" : pointAtBuyer ? `At the buyer's price, ${rs(point.price)}` : `At ${rs(point.price)} per piece`
          }
        />
      )}

      {floor && stretch && (
        <Card>
          <CardContent className="space-y-4">
            <PriceSlider floor={floor.price} stretch={stretch.price} value={price} onChange={setPrice} />
            {buyer && !atBuyer && (
              <button type="button" className="text-sm underline" onClick={() => setPrice(buyer.price)}>
                Back to the buyer&apos;s price ({rs(buyer.price)})
              </button>
            )}
          </CardContent>
        </Card>
      )}

      <PriceChips points={result.price_points} onPick={setPrice} />

      <div className="grid gap-4 md:grid-cols-2">
        <Card>
          <CardHeader>
            <CardTitle className="text-lg">Cost per piece</CardTitle>
          </CardHeader>
          <CardContent className="space-y-4">
            <div className="grid grid-cols-2 gap-3">
              <div className="rounded-lg border px-3 py-2">
                <div className="text-3xl font-bold tabular-nums">{rs(result.expected_cost)}</div>
                <div className="text-sm text-muted-foreground">Expected</div>
              </div>
              <div className="rounded-lg border-2 border-slate-700 px-3 py-2">
                <div className="text-3xl font-bold tabular-nums">{rs(result.worst_cost)}</div>
                <div className="text-sm text-muted-foreground">Worst case (used for the light)</div>
              </div>
            </div>
            <BreakdownBar lines={result.breakdown} />
            {best && <div className="text-sm text-muted-foreground">Best supplier: {best}</div>}
          </CardContent>
        </Card>

        <Card>
          <CardHeader>
            {/* Reasons and options come with the costing at the buyer's price; the slider does not change them. */}
            <CardTitle className="text-lg">
              {buyer ? `Why, at the buyer's price (${rs(buyer.price)})` : "Why, and what you can do"}
            </CardTitle>
          </CardHeader>
          <CardContent className="space-y-4">
            <BulletList title="Reasons" items={result.reasons} empty="No concerns." />
            <BulletList title="Options" items={result.options} empty="Nothing to change." />
          </CardContent>
        </Card>
      </div>

      {(result.warnings.length > 0 || result.stale_rate_ids.length > 0) && (
        <div className="rounded-lg border border-amber-400 bg-amber-50 px-4 py-3 text-amber-900">
          <div className="flex items-center gap-2 font-semibold">
            <TriangleAlert className="size-5" /> Old rates were left out
          </div>
          <ul className="mt-1 list-disc pl-7">
            {result.warnings.map((w) => (
              <li key={w}>{w}</li>
            ))}
            {result.warnings.length === 0 && (
              <li>{result.stale_rate_ids.length} stale rate(s) skipped. Ask the supplier for a fresh rate.</li>
            )}
          </ul>
        </div>
      )}
    </div>
  );
}

function BulletList({ title, items, empty }: { title: string; items: string[]; empty: string }) {
  return (
    <div>
      <div className="font-medium">{title}</div>
      {items.length === 0 ? (
        <div className="text-sm text-muted-foreground">{empty}</div>
      ) : (
        <ul className="mt-1 list-disc space-y-1 pl-5">
          {items.map((t) => (
            <li key={t}>{t}</li>
          ))}
        </ul>
      )}
    </div>
  );
}
