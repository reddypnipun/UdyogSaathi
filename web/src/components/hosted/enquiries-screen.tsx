"use client";
import { useCallback, useEffect, useRef, useState } from "react";
import { ChevronRight, Clock, Calculator, Loader2, RefreshCw, TriangleAlert } from "lucide-react";
import { CostingPanel } from "@/components/procurement/costing-panel";
import { deliveryLabel } from "@/lib/delivery";
import { dateTimeOf } from "@/lib/format";
import { hostedClient as client } from "@/lib/hosted/runtime";
import type { Enquiry, EnquiryResult, Party, PricePoint, QuoteRow } from "@/lib/types";
import { cn } from "@/lib/utils";
import { errorText, scoped } from "./shared";

const QUOTE_WORDS: Record<QuoteRow["status"], string> = {
  draft: "Draft",
  pending_approval: "Waiting for your approval",
  approved: "Approved",
  sent: "Sent: WhatsApp accepted it",
  rejected: "Rejected",
  expired: "Expired before a decision",
};

export function EnquiriesScreen({ isOwner }: { isOwner: boolean }) {
  const [items, setItems] = useState<Enquiry[]>([]);
  const [buyers, setBuyers] = useState<Record<string, Party>>({});
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [result, setResult] = useState<EnquiryResult | null>(null);
  const [resultState, setResultState] = useState<"idle" | "waiting" | "costed" | "unknown" | "error">("idle");
  const [quotes, setQuotes] = useState<QuoteRow[]>([]);
  const [price, setPrice] = useState("");
  const [activePoint, setActivePoint] = useState<PricePoint | null>(null);
  const [priceBusy, setPriceBusy] = useState(false);
  const [priceError, setPriceError] = useState("");
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const priceSeq = useRef(0);

  const loadList = useCallback(async () => {
    const epoch = client.epoch;
    const [enquiries, parties] = await Promise.all([
      scoped<Enquiry[]>("GET", "/enquiries"),
      scoped<Party[]>("GET", "/parties").catch(() => [] as Party[]),
    ]);
    if (!client.isCurrent(epoch)) return;
    setItems(enquiries);
    setBuyers(Object.fromEntries(parties.map((p) => [p.id, p])));
  }, []);

  useEffect(() => {
    const timer = setTimeout(() => {
      void loadList()
        .catch((e) => setError(errorText(e)))
        .finally(() => setLoading(false));
    }, 0);
    return () => clearTimeout(timer);
  }, [loadList]);

  const open = useCallback(
    async (id: string) => {
      setSelectedId(id);
      setResult(null);
      setResultState("waiting");
      setQuotes([]);
      setActivePoint(null);
      setPrice("");
      setPriceError("");
      const epoch = client.epoch;
      try {
        const r = await scoped<EnquiryResult>("GET", `/enquiries/${encodeURIComponent(id)}/result`);
        if (!client.isCurrent(epoch)) return;
        if (r.enquiry_id === id) {
          setResult(r);
          setResultState("costed");
          const allQuotes = await scoped<QuoteRow[]>("GET", "/quotes").catch(() => [] as QuoteRow[]);
          if (client.isCurrent(epoch)) setQuotes(allQuotes.filter((q) => q.enquiry_id === id));
        } else {
          setResultState("unknown");
        }
      } catch (e) {
        if (!client.isCurrent(epoch)) return;
        const status = (e as { status?: number })?.status;
        if (status === 409) setResultState("waiting");
        else if (status === 404) setResultState("unknown");
        else {
          setResultState("error");
          setError(errorText(e));
        }
      }
    },
    []
  );

  // Debounced engine price check through the API — no maths in the browser.
  useEffect(() => {
    if (!selectedId || !price.trim()) return;
    const mine = ++priceSeq.current;
    const t = setTimeout(async () => {
      setPriceBusy(true);
      try {
        const point = await scoped<PricePoint>(
          "GET",
          `/enquiries/${encodeURIComponent(selectedId)}/price?p=${encodeURIComponent(price.trim())}`
        );
        if (mine === priceSeq.current) {
          setActivePoint(point);
          setPriceError("");
        }
      } catch (e) {
        if (mine === priceSeq.current) {
          setActivePoint(null);
          setPriceError(errorText(e));
        }
      } finally {
        if (mine === priceSeq.current) setPriceBusy(false);
      }
    }, 400);
    return () => clearTimeout(t);
  }, [price, selectedId]);

  const selected = items.find((e) => e.id === selectedId) ?? null;

  return (
    <div className="space-y-6">
      <header className="flex flex-wrap items-end justify-between gap-3">
        <div className="space-y-1.5">
          <p className="h-kicker">Enquiries · engine costing</p>
          <h1 className="h-title">Enquiries &amp; profitability</h1>
          <p className="h-subtitle">
            Stored enquiries and their engine results. Every cost, margin and light is calculated by the engine — this
            screen only reads and presents them.
          </p>
        </div>
        <button
          type="button"
          className="h-btn h-btn-outline"
          disabled={loading}
          onClick={() => {
            setLoading(true);
            void loadList()
              .catch((e) => setError(errorText(e)))
              .finally(() => setLoading(false));
            if (selectedId) void open(selectedId);
          }}
        >
          <RefreshCw className={cn("size-4", loading && "animate-spin")} aria-hidden /> Refresh
        </button>
      </header>
      {!isOwner && (
        <p className="h-info-note">You are viewing as a member: owner-only floor pricing is hidden here even when the engine returns it.</p>
      )}
      {error && (
        <p role="alert" className="h-alert flex gap-2">
          <TriangleAlert className="mt-0.5 size-4 shrink-0" aria-hidden />
          <span>{error}</span>
        </p>
      )}

      <div className="grid gap-5 lg:grid-cols-[minmax(0,0.85fr)_minmax(0,1.45fr)]">
        <section className="h-card space-y-3 p-4 sm:p-5" aria-labelledby="enquiry-list-title">
          <h2 id="enquiry-list-title" className="text-lg font-bold text-[var(--h-navy)]">
            Enquiries so far
          </h2>
          {loading && items.length === 0 ? (
            <p role="status" className="h-help flex items-center gap-2">
              <Loader2 className="size-4 animate-spin" aria-hidden /> Loading enquiries…
            </p>
          ) : items.length === 0 ? (
            <p className="h-card-quiet p-4 text-sm text-[var(--h-ink-soft)]">
              No enquiries yet. Ask the agent to read a buyer enquiry — it creates and costs it only when product,
              quantity and place are known.
            </p>
          ) : (
            <ul className="space-y-2">
              {items.map((e) => (
                <li key={e.id}>
                  <button
                    type="button"
                    className={cn(
                      "h-card-quiet block w-full p-3 text-left transition-colors hover:bg-[var(--h-paper-muted)]",
                      selectedId === e.id && "border-[var(--h-steel)] bg-[var(--h-steel-soft)]"
                    )}
                    aria-pressed={selectedId === e.id}
                    onClick={() => void open(e.id)}
                  >
                    <div className="flex items-center justify-between gap-2">
                      <span className="min-w-0 truncate text-sm font-bold text-[var(--h-navy)]">
                        {(e.buyer_id && (buyers[e.buyer_id]?.name ?? e.buyer_id)) || "Buyer not known yet"}
                      </span>
                      <ChevronRight className="size-4 shrink-0 text-[var(--h-ink-soft)]" aria-hidden />
                    </div>
                    <p className="mt-1 text-sm text-[var(--h-ink)]">
                      {e.qty} {e.product}
                      {e.place ? `, ${e.place}` : ""}
                    </p>
                    <p className="h-help mt-1">
                      {e.buyer_price ? `Buyer asks Rs ${e.buyer_price} a piece · ` : ""}
                      {e.freight_payer === "buyer" ? "Buyer pays freight" : "We pay freight"} · {dateTimeOf(e.created_at)}
                    </p>
                  </button>
                </li>
              ))}
            </ul>
          )}
        </section>

        <section className="min-w-0 space-y-5" aria-labelledby="costing-title">
          {!selected ? (
            <div className="h-card border-dashed p-6 text-sm text-[var(--h-ink-soft)]">
              <Calculator className="mb-2 size-6 text-[var(--h-steel)]" aria-hidden />
              <p className="font-semibold text-[var(--h-navy)]">Choose an enquiry</p>
              <p className="mt-1">Its costing, price points and quotes will open here.</p>
            </div>
          ) : resultState === "waiting" ? (
            <div className="h-card space-y-2 p-6 text-sm">
              <p className="flex items-center gap-2 font-semibold text-[var(--h-navy)]">
                <Clock className="size-4" aria-hidden /> Not costed yet
              </p>
              <p className="h-help">
                The stored enquiry exists but has no costing result yet. Refresh to check again; ask the agent on the
                Agent desk if it stays uncosted.
              </p>
              <button type="button" className="h-btn h-btn-outline h-btn-sm" onClick={() => void open(selected.id)}>
                Check again
              </button>
            </div>
          ) : resultState === "unknown" ? (
            <p className="h-alert">No such enquiry in this workspace. Choose another enquiry from the list.</p>
          ) : result && resultState === "costed" ? (
            <>
              <div>
                <p className="h-kicker">Costing</p>
                <h2 id="costing-title" className="mt-0.5 text-xl font-bold text-[var(--h-navy)]">
                  {selected.qty} {selected.product}
                  {selected.place ? ` — ${selected.place}` : ""}
                </h2>
              </div>
              <CostingPanel
                result={result}
                activePoint={activePoint}
                showOwnerPricing={isOwner}
                supplierName={(id) => (id ? buyers[id]?.name ?? null : null)}
                onPick={(p) => setPrice(p)}
              />
              <div className="h-card space-y-3 p-4 sm:p-5">
                <div>
                  <h3 className="text-sm font-bold text-[var(--h-navy)]">Check a price with the engine</h3>
                  <p className="h-help mt-1">
                    Type any price per piece. The engine prices it through the API; try a price point above to fill it in.
                  </p>
                </div>
                <div className="flex flex-wrap items-end gap-2">
                  <div className="min-w-44 flex-1">
                    <label htmlFor="price-check" className="h-label">
                      Price per piece (Rs)
                    </label>
                    <input
                      id="price-check"
                      className="h-input"
                      inputMode="decimal"
                      value={price}
                      onChange={(e) => setPrice(e.target.value)}
                      placeholder="e.g. 125"
                      aria-busy={priceBusy}
                    />
                  </div>
                  {priceBusy && (
                    <p role="status" className="h-help flex items-center gap-1.5 pb-3">
                      <Loader2 className="size-4 animate-spin" aria-hidden /> Checking…
                    </p>
                  )}
                </div>
                {priceError && (
                  <p role="alert" className="h-alert">
                    Could not check Rs {price.trim()}: {priceError}
                  </p>
                )}
                {activePoint && !isOwner && activePoint.name === "floor" && (
                  <p className="h-help">Owner-only floor pricing is hidden for member accounts.</p>
                )}
              </div>
              {quotes.length > 0 && (
                <section className="h-card space-y-2 p-4 sm:p-5" aria-labelledby="quotes-title">
                  <h3 id="quotes-title" className="text-sm font-bold text-[var(--h-navy)]">
                    Quotes for this enquiry
                  </h3>
                  <ul className="space-y-1.5 text-sm">
                    {quotes.map((q) => (
                      <li key={q.id}>
                        <span className="h-mono text-xs">{q.id}</span>: Rs {q.price_per_piece} a piece, valid until{" "}
                        {q.valid_until}. {QUOTE_WORDS[q.status] ?? q.status}
                        {q.delivery_status ? ` · ${deliveryLabel(q.delivery_status, q.status)?.label ?? q.delivery_status}` : ""}
                      </li>
                    ))}
                  </ul>
                </section>
              )}
            </>
          ) : null}
        </section>
      </div>
    </div>
  );
}
