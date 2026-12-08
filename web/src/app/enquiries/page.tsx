"use client";
import { useRouter } from "next/navigation";
import { useEffect, useState } from "react";
import { Loader2 } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { ErrorNote } from "@/components/state";
import { EnquiryList } from "@/components/enquiries/enquiry-list";
import { api } from "@/lib/api";
import type { EnquiryCreated, EnquiryIn, Party } from "@/lib/types";

const field = "w-full rounded-md border bg-background px-3 py-2 text-base";

// When we pay freight, the cost needs our outbound freight per piece, and POST /enquiries cannot take it yet (a
// contract change for Nipun). Such an enquiry could never be costed, so the form does not send it; nothing is
// assumed (no zero freight). TODO(after the approved contract change): a required "Our freight per piece" input.
const SELLER_PAYS_NOTE =
  "Not available yet: when we pay freight, the costing needs our freight cost per piece, and the form cannot send it " +
  "yet. Ask the buyer if they collect, or cost this one by hand for now.";

export default function EnquiriesPage() {
  const router = useRouter();
  const [buyers, setBuyers] = useState<Party[]>([]);
  const [buyerId, setBuyerId] = useState("");
  const [product, setProduct] = useState("steel bracket");
  const [qty, setQty] = useState("");
  const [place, setPlace] = useState("");
  // No default: who pays freight is the owner's answer, never assumed (CLAUDE.md law 3).
  const [freightPayer, setFreightPayer] = useState<EnquiryIn["freight_payer"] | "">("");
  const [buyerPrice, setBuyerPrice] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    api
      .get<Party[]>("/parties")
      .then((ps) => setBuyers(ps.filter((p) => p.type === "buyer")))
      .catch((e) => setError(`Could not load buyers: ${e instanceof Error ? e.message : String(e)}`));
  }, []);

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    setError(null);
    if (freightPayer !== "buyer") {
      // "" = not chosen; "seller" = not supported by POST /enquiries yet (see SELLER_PAYS_NOTE). Nothing is sent.
      setError(freightPayer === "" ? "Choose who pays freight to the buyer." : SELLER_PAYS_NOTE);
      return;
    }
    const body: EnquiryIn = {
      buyer_id: buyerId || null,
      product: product.trim(),
      qty: Number(qty),
      place: place.trim(),
      freight_payer: freightPayer,
      buyer_price: buyerPrice.trim() || null,
    };
    setBusy(true);
    try {
      const res = await api.post<EnquiryCreated>("/enquiries", body);
      router.push(`/enquiries/${encodeURIComponent(res.enquiry_id)}`);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
      setBusy(false);
    }
  }

  return (
    <div className="max-w-2xl space-y-5">
      <h1 className="text-3xl font-bold">Enquiries</h1>
      <Card>
        <CardHeader>
          <CardTitle className="text-xl">New enquiry</CardTitle>
        </CardHeader>
        <CardContent>
          <form onSubmit={submit} className="space-y-4">
            <Row label="Buyer" htmlFor="buyer">
              <select id="buyer" className={field} value={buyerId} onChange={(e) => setBuyerId(e.target.value)}>
                <option value="">Not known yet</option>
                {buyers.map((b) => (
                  <option key={b.id} value={b.id}>
                    {b.name}
                    {b.city ? `, ${b.city}` : ""}
                  </option>
                ))}
              </select>
            </Row>
            <Row label="Product" htmlFor="product">
              <input id="product" className={field} required value={product} onChange={(e) => setProduct(e.target.value)} />
            </Row>
            <div className="grid gap-4 sm:grid-cols-2">
              <Row label="Quantity (pieces)" htmlFor="qty">
                <input
                  id="qty"
                  className={field}
                  type="number"
                  inputMode="numeric"
                  min={1}
                  step={1}
                  required
                  value={qty}
                  onChange={(e) => setQty(e.target.value)}
                />
              </Row>
              <Row label="Delivery place" htmlFor="place">
                <input id="place" className={field} required placeholder="e.g. Pune" value={place} onChange={(e) => setPlace(e.target.value)} />
              </Row>
            </div>
            <fieldset>
              <legend className="mb-1 text-sm font-medium">Who pays freight to the buyer?</legend>
              <div className="flex gap-3">
                {(["seller", "buyer"] as const).map((v) => (
                  <label
                    key={v}
                    className={`flex cursor-pointer items-center gap-2 rounded-md border px-4 py-2 ${freightPayer === v ? "border-slate-800 bg-slate-50" : ""}`}
                  >
                    <input type="radio" name="freight" value={v} checked={freightPayer === v} onChange={() => setFreightPayer(v)} />
                    {v === "seller" ? "We pay" : "Buyer pays"}
                  </label>
                ))}
              </div>
              {freightPayer === "seller" && (
                <p className="mt-2 rounded-md border border-amber-300 bg-amber-50 px-3 py-2 text-sm text-amber-900">{SELLER_PAYS_NOTE}</p>
              )}
            </fieldset>
            <Row label="Buyer's price per piece (Rs, optional)" htmlFor="bprice">
              <input
                id="bprice"
                className={field}
                type="number"
                inputMode="decimal"
                min={0.01}
                step={0.01}
                placeholder="e.g. 120"
                value={buyerPrice}
                onChange={(e) => setBuyerPrice(e.target.value)}
              />
            </Row>
            {error && <ErrorNote message={error} />}
            <Button type="submit" size="lg" disabled={busy || freightPayer !== "buyer"}>
              {busy && <Loader2 className="animate-spin" />} Cost this enquiry
            </Button>
          </form>
        </CardContent>
      </Card>
      <EnquiryList buyers={Object.fromEntries(buyers.map((b) => [b.id, b]))} />
    </div>
  );
}

function Row({ label, htmlFor, children }: { label: string; htmlFor: string; children: React.ReactNode }) {
  return (
    <div>
      <label htmlFor={htmlFor} className="mb-1 block text-sm font-medium">
        {label}
      </label>
      {children}
    </div>
  );
}
