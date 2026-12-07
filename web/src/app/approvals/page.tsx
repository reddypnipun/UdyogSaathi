"use client";
import { useEffect, useState } from "react";
import { CheckCircle2, Loader2, XCircle } from "lucide-react";
import { ApprovalCard } from "@/components/approvals/approval-card";
import { Badge } from "@/components/ui/badge";
import { Empty, ErrorNote, Loading } from "@/components/state";
import { ApiError, api } from "@/lib/api";
import { DELIVERY, approvalStateWords } from "@/lib/delivery";
import { dateTimeOf } from "@/lib/format";
import { type ApprovalRequest, type DecideOut, type Party, isAccepted, isDryRun } from "@/lib/types";
import { usePoll } from "@/lib/use-poll";

type Outcome = { kind: "ok" | "error" | "pending"; text: string };

// The stored approval (approved or rejected list), to report what really happened rather than what the HTTP answer
// alone suggests. null = not found there (still pending, or not readable).
async function storedApproval(id: string): Promise<ApprovalRequest | null> {
  for (const status of ["approved", "rejected"]) {
    const list = await api.get<ApprovalRequest[]>(`/approvals?status=${status}`);
    const a = list.find((x) => x.id === id);
    if (a) return a;
  }
  return null;
}

export default function ApprovalsPage() {
  const list = usePoll(() => api.get<ApprovalRequest[]>("/approvals?status=pending"));
  // Decided approvals with their stored delivery records (newest first, a few), so a dry run, an accepted send, a
  // failed or unknown send and a refusal are visible after the fact and after a refresh.
  const decided = usePoll(async () => {
    const [a, r] = await Promise.all([
      api.get<ApprovalRequest[]>("/approvals?status=approved"),
      api.get<ApprovalRequest[]>("/approvals?status=rejected"),
    ]);
    return [...a, ...r].sort((x, y) => (y.decided_at ?? "").localeCompare(x.decided_at ?? "")).slice(0, 8);
  }, 5000);
  const [parties, setParties] = useState<Record<string, string>>({});
  const [busy, setBusy] = useState<Set<string>>(new Set());
  const [hidden, setHidden] = useState<Set<string>>(new Set()); // decided here: never shown as a card again
  const [outcome, setOutcome] = useState<Outcome | null>(null);

  useEffect(() => {
    api
      .get<Party[]>("/parties")
      .then((ps) => setParties(Object.fromEntries(ps.map((p) => [p.id, p.name]))))
      .catch(() => {}); // fall back to showing the party id
  }, []);

  const nameOf = (id?: string | null) => (id ? parties[id] ?? id : "the owner");

  // Optimistic: the card disappears at once. It comes back only if the pending list still shows the approval (for
  // example after a network error before the decision). Once decided (a 200, a 422 refusal or a 502), it never comes
  // back: approving again is not possible and nothing is resent automatically.
  async function decide(a: ApprovalRequest, approved: boolean, note: string) {
    const who = nameOf(a.to_party_id);
    setBusy((s) => new Set(s).add(a.id));
    setHidden((s) => new Set(s).add(a.id));
    setOutcome({ kind: "pending", text: approved ? `Sending to ${who}...` : "Rejecting..." });
    let text: string;
    let kind: Outcome["kind"] = "ok";
    try {
      const res = await api.post<DecideOut>(`/approvals/${encodeURIComponent(a.id)}/decide`, {
        approved,
        note: note.trim() || null,
      });
      text =
        res.status !== "approved"
          ? `Rejected. Nothing was sent to ${who}.`
          : isDryRun(res.sent)
            ? `Approved. Dry run: nothing really went to ${who} on WhatsApp.`
            : isAccepted(res.sent)
              ? `Approved. WhatsApp accepted the message to ${who} (delivery not confirmed).`
              : res.sent == null
                ? `Approved. Nothing was sent: no recipient on file for ${who}.`
                : `Approved. Send result not recognised; see Recent decisions.`;
    } catch (e) {
      kind = "error";
      const msg = e instanceof Error ? e.message : String(e);
      text =
        e instanceof ApiError && e.status === 502
          ? `Approved, but not confirmed sent to ${who}: ${msg}`
          : e instanceof ApiError && e.status === 409
            ? `Already decided (maybe on WhatsApp). Nothing more was sent to ${who}.`
            : e instanceof ApiError && e.status === 422
              ? `Not sent to ${who}: ${msg}`
              : `Could not ${approved ? "approve" : "reject"}: ${msg}`;
    }
    // Reconcile with what is stored. A decided approval stays hidden. The card comes back only when the pending
    // list shows it is genuinely still pending; "not found" or "could not read" is never taken to mean pending.
    try {
      const stored = await storedApproval(a.id);
      if (stored) {
        // Add the stored state unless the message already says it (a refusal's reason is the API's 422 detail).
        if (!(stored.delivery_error && text.includes(stored.delivery_error)))
          text += ` Stored: ${approvalStateWords(stored)}.`;
      } else {
        const pending = await api.get<ApprovalRequest[]>("/approvals?status=pending");
        if (pending.some((x) => x.id === a.id))
          setHidden((s) => {
            const n = new Set(s);
            n.delete(a.id); // still pending: show it again
            return n;
          });
        else text += " (Its stored state was not found; reload the page to check before doing anything else.)";
      }
    } catch {
      text += " (Could not re-read the stored state; reload the page to check before doing anything else.)";
    }
    setOutcome({ kind, text });
    setBusy((s) => {
      const n = new Set(s);
      n.delete(a.id);
      return n;
    });
    list.refresh();
    decided.refresh();
  }

  const pending = (list.data ?? []).filter((a) => !hidden.has(a.id));

  return (
    <div className="flex flex-col gap-4 max-w-3xl">
      <div>
        <h1 className="text-3xl font-bold">Approvals</h1>
        <p className="text-muted-foreground">Nothing goes to a supplier, transporter or buyer until you approve it.</p>
      </div>

      {outcome && (
        <div
          role="status"
          className={
            outcome.kind === "ok"
              ? "flex items-center gap-2 rounded-md border border-emerald-300 bg-emerald-50 px-4 py-3 text-lg text-emerald-900"
              : outcome.kind === "pending"
                ? "flex items-center gap-2 rounded-md border border-sky-300 bg-sky-50 px-4 py-3 text-lg text-sky-900"
                : "flex items-center gap-2 rounded-md border border-red-300 bg-red-50 px-4 py-3 text-lg text-red-900"
          }
        >
          {outcome.kind === "ok" ? (
            <CheckCircle2 className="size-6 shrink-0" />
          ) : outcome.kind === "pending" ? (
            <Loader2 className="size-6 shrink-0 animate-spin" />
          ) : (
            <XCircle className="size-6 shrink-0" />
          )}
          {outcome.text}
        </div>
      )}

      {list.loading && <Loading />}
      {list.error && <ErrorNote message={list.data ? `Not refreshed: ${list.error}` : list.error} />}
      {!list.loading && pending.length === 0 && !list.error && <Empty>Nothing waiting for you.</Empty>}
      {pending.map((a) => (
        <ApprovalCard
          key={a.id}
          approval={a}
          toName={nameOf(a.to_party_id)}
          busy={busy.has(a.id)}
          onDecide={(ok, note) => decide(a, ok, note)}
        />
      ))}

      <section className="mt-2">
        <h2 className="mb-2 text-lg font-semibold">Recent decisions</h2>
        {decided.error && <ErrorNote message={decided.error} />}
        {decided.data && decided.data.length === 0 && <Empty>No decisions yet.</Empty>}
        {decided.data && decided.data.length > 0 && (
          <ul className="divide-y rounded-lg border bg-card">
            {decided.data.map((a) => {
              const d = a.delivery_status ? DELIVERY[a.delivery_status] : null;
              const tone =
                a.status === "rejected"
                  ? "bg-slate-100 text-slate-800 border-slate-300"
                  : d?.tone === "ok"
                    ? "bg-emerald-100 text-emerald-800 border-emerald-300"
                    : d?.tone === "info"
                      ? "bg-sky-100 text-sky-900 border-sky-300"
                      : "bg-red-100 text-red-800 border-red-300";
              return (
                <li key={a.id} className="flex flex-col gap-1 px-4 py-3">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="font-semibold">{a.id}</span>
                    <span className="text-sm text-muted-foreground">
                      {a.action} to {nameOf(a.to_party_id)} · {a.decided_at ? dateTimeOf(a.decided_at) : ""} · by {a.decided_by ?? "?"}
                    </span>
                  </div>
                  <Badge variant="outline" className={`w-fit whitespace-normal text-sm ${tone}`}>
                    {approvalStateWords(a)}
                  </Badge>
                </li>
              );
            })}
          </ul>
        )}
      </section>
    </div>
  );
}
