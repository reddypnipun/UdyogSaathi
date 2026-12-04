"use client";
import { useEffect, useState } from "react";
import { CheckCircle2, XCircle } from "lucide-react";
import { ApprovalCard } from "@/components/approvals/approval-card";
import { Empty, ErrorNote, Loading } from "@/components/state";
import { api } from "@/lib/api";
import type { ApprovalRequest, DecideOut, Party } from "@/lib/types";
import { usePoll } from "@/lib/use-poll";

type Outcome = { kind: "ok" | "error"; text: string };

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

  async function decide(a: ApprovalRequest, approved: boolean, note: string) {
    setBusy((s) => new Set(s).add(a.id));
    setOutcome(null);
    try {
      const res = await api.post<DecideOut>(`/approvals/${encodeURIComponent(a.id)}/decide`, {
        approved,
        note: note.trim() || null,
      });
      setHidden((s) => new Set(s).add(a.id));
      setOutcome(
        res.status === "approved"
          ? { kind: "ok", text: `Sent to ${nameOf(a.to_party_id)}` }
          : { kind: "ok", text: `Rejected. Nothing was sent to ${nameOf(a.to_party_id)}.` }
      );
      list.refresh();
    } catch (e) {
      setOutcome({ kind: "error", text: e instanceof Error ? e.message : String(e) });
    } finally {
      setBusy((s) => {
        const n = new Set(s);
        n.delete(a.id);
        return n;
      });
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
              : "flex items-center gap-2 rounded-md border border-red-300 bg-red-50 px-4 py-3 text-lg text-red-900"
          }
        >
          {outcome.kind === "ok" ? <CheckCircle2 className="size-6" /> : <XCircle className="size-6" />}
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
