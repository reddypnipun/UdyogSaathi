"use client";
import { useCallback, useEffect, useRef, useState } from "react";
import { ChevronRight, Clock, Calculator, Loader2, RefreshCw, TriangleAlert } from "lucide-react";
import { CostingPanel } from "@/components/procurement/costing-panel";
import { PriceSlider } from "@/components/enquiries/price-slider";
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
  const [newBuyer, setNewBuyer] = useState("");
  const [newProduct, setNewProduct] = useState("");
  const [newQty, setNewQty] = useState("");
  const [newPlace, setNewPlace] = useState("");
  const [newFreight, setNewFreight] = useState<"seller" | "buyer">("seller");
  const [newOutbound, setNewOutbound] = useState("");
  const [newBuyerPrice, setNewBuyerPrice] = useState("");
  // Recovery form for an enquiry the engine could not cost yet (missing information, supplied in place).
  const [diagMessage, setDiagMessage] = useState("");
  const [diagMissing, setDiagMissing] = useState<string[]>([]);
  const [fixFreight, setFixFreight] = useState<"seller" | "buyer">("buyer");
  const [fixOutbound, setFixOutbound] = useState("");
  const [fixProduct, setFixProduct] = useState("");
  const [fixQty, setFixQty] = useState("");
  const [fixPlace, setFixPlace] = useState("");
  const [fixBuyerPrice, setFixBuyerPrice] = useState("");
  const [recostBusy, setRecostBusy] = useState(false);
  const [recostNote, setRecostNote] = useState("");
  const [createBusy, setCreateBusy] = useState(false);
  const [createNote, setCreateNote] = useState("");
  const createKey = useRef<string | null>(null);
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
        if (status === 409) {
          setResultState("waiting");
          // Ask the engine why: deterministic diagnosis (recipe, confirmed rates, freight, GST…),
          // so the owner can supply exactly what is missing and recalculate this same enquiry.
          const all = await scoped<Enquiry[]>("GET", "/enquiries").catch(() => [] as Enquiry[]);
          const enq = all.find((x) => x.id === id);
          setFixFreight(enq?.freight_payer ?? "buyer");
          setFixOutbound(enq?.outbound_freight_per_piece ?? "");
          setFixProduct(enq?.product ?? "");
          setFixQty(enq ? String(enq.qty) : "");
          setFixPlace(enq?.place ?? "");
          setFixBuyerPrice(enq?.buyer_price ?? "");
          setRecostNote("");
          try {
            const diag = await scoped<{ state: string; missing: string[]; message: string }>(
              "GET", `/enquiries/${encodeURIComponent(id)}/costing-diagnosis`
            );
            if (!client.isCurrent(epoch)) return;
            setDiagMissing(diag.missing ?? []);
            setDiagMessage(diag.message ?? "");
            if (diag.state === "costable") setDiagMessage("This enquiry can be costed now — press Recalculate.");
          } catch { /* diagnosis is advisory; the form below still lets the owner recalculate */ }
        }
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
    if (!isOwner || !selectedId || !price.trim()) return;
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
  }, [isOwner, price, selectedId]);

  const createEnquiry = async (ev: React.FormEvent) => {
    ev.preventDefault();
    if (createBusy || !newProduct.trim() || !newQty.trim()) return;
    createKey.current ??= crypto.randomUUID();
    setCreateBusy(true); setCreateNote(""); setError("");
    try {
      const created = await scoped<{ enquiry_id: string }>("POST", "/hosted/enquiries", {
        buyer_id: newBuyer || null,
        product: newProduct.trim(),
        qty: Number(newQty),
        place: newPlace.trim() || null,
        freight_payer: newFreight,
        ...(newFreight === "seller" && newOutbound.trim() ? { outbound_freight_per_piece: newOutbound.trim() } : {}),
        buyer_price: newBuyerPrice.trim() ? newBuyerPrice.trim() : null,
        idempotency_key: createKey.current,
      });
      createKey.current = null;
      setCreateNote("Enquiry created — the agent is costing it now. It appears in the list below once stored.");
      // Hosted creation queues the agent. The enquiry row can appear after the 201 response, so wait for
      // that row before opening its result; a premature 404 would otherwise look like an unknown enquiry.
      let stored = false;
      for (let attempt = 0; attempt < 40; attempt++) {
        const all = await scoped<Enquiry[]>("GET", "/enquiries");
        if (all.some((item) => item.id === created.enquiry_id)) { stored = true; break; }
        await new Promise((resolve) => setTimeout(resolve, 500));
      }
      await loadList();
      if (!stored) {
        setCreateNote("Enquiry queued. It is still being processed; use Refresh to open it when it appears.");
        return;
      }
      await open(created.enquiry_id);
    } catch (err) {
      setCreateNote(`Could not create enquiry: ${errorText(err)} Retry reuses the same submission key.`);
    } finally { setCreateBusy(false); }
  };

  // Recalculate this same enquiry in place (never a duplicate) with the owner's supplied details.
  const recalculate = async () => {
    if (!selectedId || recostBusy) return;
    setRecostBusy(true); setRecostNote("");
    try {
      const body: Record<string, unknown> = {
        freight_payer: fixFreight,
        product: fixProduct.trim() || undefined,
        qty: fixQty.trim() ? Number(fixQty) : undefined,
        place: fixPlace.trim() || undefined,
        buyer_price: fixBuyerPrice.trim() || null,
      };
      if (fixFreight === "seller" && fixOutbound.trim()) body.outbound_freight_per_piece = fixOutbound.trim();
      await scoped("POST", `/enquiries/${encodeURIComponent(selectedId)}/recost`, body);
      setRecostNote("Recalculated — the costing is below.");
      await loadList();
      await open(selectedId);
    } catch (e) {
      setRecostNote(`Still not costable: ${errorText(e)} Supply the missing detail and recalculate again — this enquiry is kept, no duplicate is created.`);
    } finally { setRecostBusy(false); }
  };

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

{isOwner && (
        <details className="h-card h-create-enquiry p-4 sm:p-5">
          <summary className="flex cursor-pointer items-center justify-between gap-2">
            <h2 id="new-enquiry-title" className="text-base font-bold text-[var(--h-navy)]">New enquiry</h2>
            <span className="h-help">Open form</span>
          </summary>
          <p className="h-help mt-3">Creates the enquiry in this workspace and queues the agent to cost it with the engine.</p>
          <form onSubmit={(ev) => void createEnquiry(ev)} className="mt-3 grid gap-3 sm:grid-cols-2">
            <div>
              <label htmlFor="new-buyer" className="h-label">Buyer (optional)</label>
              <select id="new-buyer" className="h-select" value={newBuyer} onChange={(ev) => setNewBuyer(ev.target.value)}>
                <option value="">Not known yet</option>
                {Object.values(buyers).filter((p) => p.type === "buyer").map((p) => (
                  <option key={p.id} value={p.id}>{p.name}</option>
                ))}
              </select>
            </div>
            <div>
              <label htmlFor="new-product" className="h-label">Product</label>
              <input id="new-product" className="h-input" required value={newProduct} onChange={(ev) => setNewProduct(ev.target.value)} placeholder="e.g. MS brackets" />
            </div>
            <div>
              <label htmlFor="new-qty" className="h-label">Quantity (pieces)</label>
              <input id="new-qty" className="h-input" required inputMode="numeric" value={newQty} onChange={(ev) => setNewQty(ev.target.value)} placeholder="200" />
            </div>
            <div>
              <label htmlFor="new-place" className="h-label">Delivery place (optional)</label>
              <input id="new-place" className="h-input" value={newPlace} onChange={(ev) => setNewPlace(ev.target.value)} placeholder="Pune" />
            </div>
            <div>
              <label htmlFor="new-freight" className="h-label">Who pays freight</label>
              <select id="new-freight" className="h-select" value={newFreight} onChange={(ev) => setNewFreight(ev.target.value as "seller" | "buyer")}>
                <option value="seller">We pay (seller)</option>
                <option value="buyer">Buyer pays</option>
              </select>
            </div>
            <div>
              <label htmlFor="new-price" className="h-label">Buyer&apos;s price per piece, Rs (optional)</label>
              <input id="new-price" className="h-input" inputMode="decimal" value={newBuyerPrice} onChange={(ev) => setNewBuyerPrice(ev.target.value)} />
            </div>
            {newFreight === "seller" && (
              <div>
                <label htmlFor="new-outbound" className="h-label">Our outbound freight per piece, Rs</label>
                <input id="new-outbound" className="h-input" inputMode="decimal" value={newOutbound} onChange={(ev) => setNewOutbound(ev.target.value)} placeholder="Needed to cost it when we pay freight" />
                <p className="h-help mt-1">Leave blank and the enquiry will ask for it before it can be costed.</p>
              </div>
            )}
            <div className="sm:col-span-2">
              <button type="submit" className="h-btn h-btn-primary" disabled={createBusy} aria-busy={createBusy}>
                {createBusy && <Loader2 className="size-4 animate-spin" aria-hidden />} Create enquiry &amp; cost it
              </button>
              {createNote && <p role="status" className="h-help mt-2">{createNote}</p>}
            </div>
          </form>
        </details>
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
            <div className="h-card space-y-3 p-6 text-sm">
              <p className="flex items-center gap-2 font-semibold text-[var(--h-navy)]">
                <Clock className="size-4" aria-hidden /> Not costed yet
              </p>
              <p className="h-help">
                This enquiry is stored but the engine could not cost it yet
                {diagMessage ? `: ${diagMessage}` : "."}
                {diagMissing.length > 0 && <> Still missing: {diagMissing.join(", ")}.</>}
              </p>
              {isOwner ? (
                <form
                  className="grid gap-3 sm:grid-cols-2"
                  onSubmit={(e) => { e.preventDefault(); void recalculate(); }}
                >
                  <div>
                    <label htmlFor="fix-product" className="h-label">Product</label>
                    <input id="fix-product" className="h-input" value={fixProduct} onChange={(e) => setFixProduct(e.target.value)} />
                  </div>
                  <div>
                    <label htmlFor="fix-qty" className="h-label">Quantity (pieces)</label>
                    <input id="fix-qty" className="h-input" inputMode="numeric" value={fixQty} onChange={(e) => setFixQty(e.target.value)} />
                  </div>
                  <div>
                    <label htmlFor="fix-place" className="h-label">Delivery place</label>
                    <input id="fix-place" className="h-input" value={fixPlace} onChange={(e) => setFixPlace(e.target.value)} />
                  </div>
                  <div>
                    <label htmlFor="fix-freight" className="h-label">Who pays freight</label>
                    <select id="fix-freight" className="h-select" value={fixFreight} onChange={(e) => setFixFreight(e.target.value as "seller" | "buyer")}>
                      <option value="seller">We pay (seller)</option>
                      <option value="buyer">Buyer pays</option>
                    </select>
                  </div>
                  {fixFreight === "seller" && (
                    <div>
                      <label htmlFor="fix-outbound" className="h-label">Our outbound freight per piece (Rs)</label>
                      <input id="fix-outbound" className="h-input" inputMode="decimal" value={fixOutbound} onChange={(e) => setFixOutbound(e.target.value)} placeholder="Required when we pay freight" />
                    </div>
                  )}
                  <div>
                    <label htmlFor="fix-buyer-price" className="h-label">Buyer price per piece, Rs (optional)</label>
                    <input id="fix-buyer-price" className="h-input" inputMode="decimal" value={fixBuyerPrice} onChange={(e) => setFixBuyerPrice(e.target.value)} />
                  </div>
                  <div className="sm:col-span-2 flex flex-wrap items-center gap-2">
                    <button type="submit" className="h-btn h-btn-primary h-btn-sm" disabled={recostBusy} aria-busy={recostBusy}>
                      {recostBusy && <Loader2 className="size-4 animate-spin" aria-hidden />} Recalculate this enquiry
                    </button>
                    <button type="button" className="h-btn h-btn-outline h-btn-sm" onClick={() => void open(selected.id)}>
                      Check again
                    </button>
                  </div>
                  {recostNote && <p role="status" className="h-help sm:col-span-2">{recostNote}</p>}
                  <p className="h-help sm:col-span-2">
                    Recalculating updates this same enquiry — no duplicate is created. If a confirmed rate, recipe
                    or GST treatment is missing, fix that on the Rates &amp; comparison or Settings screen, then recalculate.
                  </p>
                </form>
              ) : (
                <p className="h-help">Ask the owner to supply the missing details and recalculate.</p>
              )}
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
                activePoint={!priceBusy && !priceError && activePoint && Number(activePoint.price) === Number(price)
                  ? activePoint : null}
                showOwnerPricing={isOwner}
                supplierName={(id) => (id ? buyers[id]?.name ?? null : null)}
                onPick={isOwner ? (p) => setPrice(p) : undefined}
              />
              {isOwner && <div className="h-card space-y-3 p-4 sm:p-5">
                <div>
                  <h3 className="text-sm font-bold text-[var(--h-navy)]">Check a price with the engine</h3>
                  <p className="h-help mt-1">
                    Type any price per piece. The engine prices it through the API; try a price point above to fill it in.
                  </p>
                </div>
{(() => {
                  const floor = result.price_points.find((p) => p.name === "floor");
                  const stretch = result.price_points.find((p) => p.name === "stretch");
                  const suggested = result.price_points.find((p) => p.name === "suggested");
                  if (!floor || !stretch) return null;
                  return (
                    <div className="mb-3">
                      <PriceSlider floor={floor.price} stretch={stretch.price} value={price || suggested?.price || floor.price} onChange={setPrice} />
                    </div>
                  );
                })()}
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
              </div>}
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
