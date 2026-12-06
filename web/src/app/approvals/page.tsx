"use client";
import { useEffect, useState } from "react";
import { CheckCircle2, Loader2, XCircle } from "lucide-react";
import { ApprovalCard } from "@/components/approvals/approval-card";
import { Empty, ErrorNote, Loading } from "@/components/state";
import { ApiError, api } from "@/lib/api";
import { type ApprovalRequest, type DecideOut, type Party, isDryRun } from "@/lib/types";
import { usePoll } from "@/lib/use-poll";

type Outcome = { kind: "ok" | "error" | "pending"; text: string };

export default function ApprovalsPage() {
  const list = usePoll(() => api.get<ApprovalRequest[]>("/approvals?status=pending"));
  const [parties, setParties] = useState<Record<string, string>>({});
  const [busy, setBusy] = useState<Set<string>>(new Set());
  const [hidden, setHidden] = useState<Set<string>>(new Set()); // optimistic: decided cards disappear at once
  const [outcome, setOutcome] = useState<Outcome | null>(null);

  useEffect(() => {
    api
      .get<Party[]>("/parties")
      .then((ps) => setParties(Object.fromEntries(ps.map((p) => [p.id, p.name]))))
      .catch(() => {}); // fall back to showing the party id
  }, []);

  const nameOf = (id?: string | null) => (id ? parties[id] ?? id : "the owner");

  // Optimistic: the card disappears at once; it comes back with the error if the API refuses.
  // (The API also runs the agent on the decision, so the reply can take a few seconds.)
  async function decide(a: ApprovalRequest, approved: boolean, note: string) {
    const who = nameOf(a.to_party_id);
    setBusy((s) => new Set(s).add(a.id));
    setHidden((s) => new Set(s).add(a.id));
    setOutcome({ kind: "pending", text: approved ? `Sending to ${who}...` : "Rejecting..." });
    try {
      const res = await api.post<DecideOut>(`/approvals/${encodeURIComponent(a.id)}/decide`, {
        approved,
        note: note.trim() || null,
      });
      if (res.status === "approved") {
        setOutcome(
          isDryRun(res.sent)
            ? { kind: "ok", text: `Approved. Dry run: nothing really went to ${who} on WhatsApp.` }
            : res.sent != null
              ? { kind: "ok", text: `Sent to ${who}` }
              : { kind: "ok", text: `Approved. Nothing was sent: no recipient on file for ${who}.` }
        );
      } else {
        setOutcome({ kind: "ok", text: `Rejected. Nothing was sent to ${who}.` });
      }
    } catch (e) {
      const msg = e instanceof Error ? e.message : String(e);
      if (e instanceof ApiError && e.status === 502) {
        // The approval stays approved but the message failed or may have gone out (API detail says which).
        // Keep the card hidden: approving again is not possible, and nothing is resent automatically.
        setOutcome({ kind: "error", text: `Approved, but not confirmed sent to ${who}: ${msg}` });
        return;
      }
      const text =
        e instanceof ApiError && e.status === 409
          ? `Already decided (maybe on WhatsApp). Nothing more was sent to ${who}.`
          : e instanceof ApiError && e.status === 422
            ? `Not sent to ${who}: ${msg}`
            : `Could not ${approved ? "approve" : "reject"}: ${msg}`;
      setOutcome({ kind: "error", text });
      setHidden((s) => {
        const n = new Set(s);
        n.delete(a.id); // show the card again; the next poll drops it if it is no longer pending
        return n;
      });
    } finally {
      setBusy((s) => {
        const n = new Set(s);
        n.delete(a.id);
        return n;
      });
      list.refresh();
    }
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
            <CheckCircle2 className="size-6" />
          ) : outcome.kind === "pending" ? (
            <Loader2 className="size-6 animate-spin" />
          ) : (
            <XCircle className="size-6" />
          )}
          {outcome.text}
        </div>
      )}

      {list.loading && <Loading />}
      {list.error && <ErrorNote message={list.error} />}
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
    </div>
  );
}
