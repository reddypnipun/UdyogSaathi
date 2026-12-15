"use client";
// Overview: the owner's morning view. What waits for a decision, the best confirmed supplier rates, open enquiries
// and recent quotes, each one tap from its full page. Display only: counts and the API's own figures, no maths.
import { Suspense, useEffect, useState } from "react";
import Link from "next/link";
import { ArrowRight, BookOpen, Calculator, CheckCircle2, FileText, Hand, Inbox, Plus, Trophy } from "lucide-react";
import { AlertsCard } from "@/components/rates/alerts-card";
import { MarketCard } from "@/components/rates/market-card";
import { rateStatus } from "@/components/rates/rate-table";
import { Empty, ErrorNote, Loading } from "@/components/state";
import { Button } from "@/components/ui/button";
import { api } from "@/lib/api";
import { useWorkspace } from "@/lib/auth";
import { deliveryLabel } from "@/lib/delivery";
import { dateOf, dateTimeOf } from "@/lib/format";
import type { ApprovalRequest, Enquiry, Party, QuoteRow, RateRow } from "@/lib/types";
import { usePoll } from "@/lib/use-poll";
import { cn } from "@/lib/utils";

const ACTION_WORDS: Record<string, string> = {
  send_quote: "Quote to buyer",
  send_message: "Message",
  request_rates: "Ask suppliers for rates",
  award_order: "Place order",
};

function landedKey(r: RateRow): number {
  const n = r.landed_per_kg != null ? Number(r.landed_per_kg) : NaN;
  return Number.isNaN(n) ? Number.POSITIVE_INFINITY : n;
}

export default function OverviewPage() {
  const ws = useWorkspace();
  const approvals = usePoll(() => api.get<ApprovalRequest[]>("/approvals?status=pending"), 5000);
  const rates = usePoll(() => api.get<RateRow[]>("/rates?include_unconfirmed=true"), 10_000);
  const enquiries = usePoll(() => api.get<Enquiry[]>("/enquiries"), 10_000);
  const quotes = usePoll(() => api.get<QuoteRow[]>("/quotes"), 10_000);
  const [parties, setParties] = useState<Record<string, string>>({});

  useEffect(() => {
    api
      .get<Party[]>("/parties")
      .then((ps) => setParties(Object.fromEntries(ps.map((p) => [p.id, p.name]))))
      .catch(() => {});
  }, []);
  const nameOf = (id?: string | null, fallback = "—") => (id ? parties[id] ?? id : fallback);

  const allRates = rates.data ?? [];
  const confirmed = allRates.filter((r) => rateStatus(r) === "confirmed").sort((a, b) => landedKey(a) - landedKey(b));
  const awaiting = allRates.filter((r) => rateStatus(r) === "awaiting");
  const pending = approvals.data ?? [];
  const quoteList = [...(quotes.data ?? [])].reverse();

  return (
    <div className="flex flex-col gap-6">
      <div className="flex flex-wrap items-end justify-between gap-3">
        <div>
          <p className="h-5 text-sm text-muted-foreground">
            <Suspense fallback={null}>
              <Today />
            </Suspense>
          </p>
          <h1 className="text-3xl font-bold tracking-tight">Namaste, {ws.businessName}</h1>
          <p className="text-muted-foreground">Here is what needs you today.</p>
        </div>
        <div className="flex flex-wrap gap-2">
          <Button asChild variant="outline">
            <Link href="/rates">
              <BookOpen /> Supplier rates
            </Link>
          </Button>
          <Button asChild>
            <Link href="/enquiries">
              <Plus /> New enquiry
            </Link>
          </Button>
        </div>
      </div>

      <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
        <Stat
          href="/approvals"
          icon={Inbox}
          label="Waiting for your approval"
          value={approvals.data ? pending.length : null}
          note={pending.length ? "Nothing goes out until you say yes" : "All clear"}
          urgent={pending.length > 0}
        />
        <Stat
          href="/rates"
          icon={Hand}
          label="Rates to confirm"
          value={rates.data ? awaiting.length : null}
          note={`${confirmed.length} confirmed rate${confirmed.length === 1 ? "" : "s"} in use`}
          urgent={awaiting.length > 0}
        />
        <Stat href="/enquiries" icon={Calculator} label="Enquiries" value={enquiries.data?.length ?? null} note="Open one to see costing and profit" />
        <Stat
          href="/approvals"
          icon={FileText}
          label="Quotes"
          value={quotes.data?.length ?? null}
          note={`${quoteList.filter((q) => q.status === "pending_approval").length} waiting for approval`}
        />
      </div>

      <div className="grid gap-6 xl:grid-cols-[minmax(0,1.4fr)_minmax(0,1fr)]">
        <div className="flex min-w-0 flex-col gap-6">
          <Panel title="Needs your decision" href="/approvals" link="Open approvals">
            {approvals.loading && !approvals.data && <Loading />}
            {approvals.error && <ErrorNote message={approvals.error} />}
            {approvals.data && pending.length === 0 && <Empty>Nothing is waiting. The agent will ask here before anything goes out.</Empty>}
            <ul className="flex flex-col gap-2">
              {pending.slice(0, 4).map((a) => (
                <li key={a.id}>
                  <Link href="/approvals" className="block rounded-lg border bg-amber-50/60 px-4 py-3 transition hover:border-amber-300 hover:bg-amber-50">
                    <div className="flex flex-wrap items-center gap-2 text-sm">
                      <span className="rounded bg-amber-200/70 px-2 py-0.5 font-semibold text-amber-950">{ACTION_WORDS[a.action] ?? a.action}</span>
                      <span className="font-medium">to {nameOf(a.to_party_id, "the owner")}</span>
                      <span className="ml-auto text-xs text-muted-foreground">{dateTimeOf(a.created_at)}</span>
                    </div>
                    <p className="mt-1.5 line-clamp-2 text-sm text-foreground/80">{a.preview_text}</p>
                  </Link>
                </li>
              ))}
            </ul>
          </Panel>

          <Panel title="Recent enquiries" href="/enquiries" link="All enquiries">
            {enquiries.loading && !enquiries.data && <Loading />}
            {enquiries.error && <ErrorNote message={enquiries.error} />}
            {enquiries.data?.length === 0 && <Empty>No enquiries yet. Add one, or forward a buyer&apos;s message to the agent.</Empty>}
            <ul className="divide-y">
              {(enquiries.data ?? []).slice(0, 5).map((e) => (
                <li key={e.id}>
                  <Link href={`/enquiries/${encodeURIComponent(e.id)}`} className="flex items-center gap-3 py-3 hover:bg-muted/40">
                    <span className="grid size-9 shrink-0 place-items-center rounded-lg bg-secondary text-secondary-foreground">
                      <Calculator className="size-4" />
                    </span>
                    <div className="min-w-0 flex-1">
                      <div className="truncate font-medium">{nameOf(e.buyer_id, "Buyer not known yet")}</div>
                      <div className="truncate text-sm text-muted-foreground">
                        {e.qty} {e.product}
                        {e.place ? ` · ${e.place}` : ""}
                        {e.buyer_price ? ` · buyer asks Rs ${e.buyer_price}` : ""}
                      </div>
                    </div>
                    <span className="hidden text-sm font-medium text-primary sm:inline">Costing</span>
                    <ArrowRight className="size-4 text-muted-foreground" />
                  </Link>
                </li>
              ))}
            </ul>
          </Panel>

          <Panel title="Quotes" href="/approvals" link="Approvals">
            {quotes.error && <ErrorNote message={quotes.error} />}
            {quotes.data?.length === 0 && <Empty>No quotes yet.</Empty>}
            {quoteList.length > 0 && (
              <div className="overflow-x-auto">
                <table className="w-full text-sm">
                  <thead className="text-left text-xs uppercase tracking-wide text-muted-foreground">
                    <tr>
                      <th className="py-2 pr-3 font-medium">Buyer</th>
                      <th className="py-2 pr-3 font-medium">Price / piece</th>
                      <th className="py-2 pr-3 font-medium">Valid until</th>
                      <th className="py-2 font-medium">Status</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y">
                    {quoteList.slice(0, 6).map((q) => (
                      <tr key={q.id}>
                        <td className="py-2.5 pr-3 font-medium">{nameOf(q.buyer_id, "—")}</td>
                        <td className="py-2.5 pr-3 tabular-nums">Rs {q.price_per_piece}</td>
                        <td className="py-2.5 pr-3">{q.valid_until ? dateOf(q.valid_until) : "—"}</td>
                        <td className="py-2.5">
                          <QuoteStatus q={q} />
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </Panel>
        </div>

        <div className="flex min-w-0 flex-col gap-6">
          <Panel title="Best supplier rates" href="/rates" link="Rate book">
            {rates.loading && !rates.data && <Loading />}
            {rates.error && <ErrorNote message={rates.error} />}
            {rates.data && confirmed.length === 0 && <Empty>No confirmed rates yet. Confirm one on Supplier rates.</Empty>}
            <ul className="flex flex-col gap-2">
              {confirmed.slice(0, 5).map((r, i) => (
                <li key={r.id} className={cn("flex items-center gap-3 rounded-lg border px-3 py-2.5", i === 0 && "border-emerald-300 bg-emerald-50/60")}>
                  {i === 0 ? <Trophy className="size-5 shrink-0 text-emerald-700" aria-label="Cheapest" /> : <CheckCircle2 className="size-5 shrink-0 text-muted-foreground" />}
                  <div className="min-w-0 flex-1">
                    <div className="truncate font-medium">{r.party_name ?? nameOf(r.party_id)}</div>
                    <div className="truncate text-xs text-muted-foreground">
                      {r.material} · valid till {dateOf(r.valid_until)}
                    </div>
                  </div>
                  <div className="text-right">
                    <div className="font-bold tabular-nums">Rs {r.landed_per_kg ?? r.rate_per_kg_ex_gst}</div>
                    <div className="text-xs text-muted-foreground">{r.landed_per_kg ? "landed / kg" : "/ kg ex-GST"}</div>
                  </div>
                </li>
              ))}
            </ul>
            {awaiting.length > 0 && (
              <Link href="/rates" className="mt-3 flex items-center gap-2 rounded-lg bg-amber-50 px-3 py-2 text-sm font-medium text-amber-950 hover:bg-amber-100">
                <Hand className="size-4" /> {awaiting.length} new rate{awaiting.length === 1 ? "" : "s"} waiting for your OK
                <ArrowRight className="ml-auto size-4" />
              </Link>
            )}
          </Panel>
          <MarketCard />
          <AlertsCard />
        </div>
      </div>
    </div>
  );
}

function Stat({
  href,
  icon: Icon,
  label,
  value,
  note,
  urgent = false,
}: {
  href: string;
  icon: typeof Inbox;
  label: string;
  value: number | null;
  note: string;
  urgent?: boolean;
}) {
  return (
    <Link
      href={href}
      className={cn(
        "group flex flex-col gap-1 rounded-xl border bg-card p-4 shadow-sm transition hover:-translate-y-0.5 hover:shadow-md",
        urgent && "border-amber-300 bg-gradient-to-br from-amber-50 to-card"
      )}
    >
      <div className="flex items-center justify-between">
        <span className="text-sm font-medium text-muted-foreground">{label}</span>
        <Icon className={cn("size-5", urgent ? "text-amber-600" : "text-muted-foreground")} />
      </div>
      <span className="text-4xl font-bold tabular-nums tracking-tight">{value ?? "—"}</span>
      <span className="text-xs text-muted-foreground">{note}</span>
    </Link>
  );
}

function Panel({ title, href, link, children }: { title: string; href: string; link: string; children: React.ReactNode }) {
  return (
    <section className="rounded-xl border bg-card p-5 shadow-sm">
      <div className="mb-3 flex items-center justify-between gap-2">
        <h2 className="text-lg font-semibold">{title}</h2>
        <Link href={href} className="flex items-center gap-1 text-sm font-medium text-primary hover:underline">
          {link} <ArrowRight className="size-4" />
        </Link>
      </div>
      {children}
    </section>
  );
}

const QUOTE_WORDS: Record<string, { label: string; className: string }> = {
  pending_approval: { label: "Waiting for you", className: "bg-amber-100 text-amber-900" },
  approved: { label: "Approved", className: "bg-sky-100 text-sky-900" },
  sent: { label: "Sent", className: "bg-emerald-100 text-emerald-900" },
  rejected: { label: "Rejected", className: "bg-red-100 text-red-900" },
  expired: { label: "Expired", className: "bg-slate-200 text-slate-700" },
  draft: { label: "Draft", className: "bg-slate-100 text-slate-700" },
};

function QuoteStatus({ q }: { q: QuoteRow }) {
  const s = QUOTE_WORDS[q.status] ?? { label: q.status, className: "bg-slate-100" };
  const d = deliveryLabel(q.delivery_status, q.status);
  return (
    <span title={d?.label} className={cn("rounded px-2 py-0.5 text-xs font-semibold", s.className)}>
      {s.label}
    </span>
  );
}

function Today() {
  return <>{new Date().toLocaleDateString("en-IN", { weekday: "long", day: "numeric", month: "long" })}</>;
}
