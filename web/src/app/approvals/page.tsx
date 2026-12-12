"use client";
import { useEffect, useState } from "react";
import { CheckCircle2, Loader2, XCircle } from "lucide-react";
import { ApprovalCard } from "@/components/approvals/approval-card";
import {
  ManualSendList,
  type ManualNote,
  openTabForWhatsApp,
  openWhatsAppFresh,
  openWords,
  rereadApproval,
} from "@/components/approvals/manual-send";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Empty, ErrorNote, Loading } from "@/components/state";
import { ApiError, USE_MOCKS, api } from "@/lib/api";
import { approveThenLink, isManualSent, manualProblem, modeView, reopenAllowed, sendTabTo } from "@/lib/assisted";
import { useCapabilities } from "@/lib/capabilities";
import { approvalStateWords, deliveryLabel } from "@/lib/delivery";
import { dateTimeOf } from "@/lib/format";
import { type ApprovalRequest, type DecideOut, type Party, type WhatsAppLinkOut, isAccepted, isDryRun } from "@/lib/types";
import { usePoll } from "@/lib/use-poll";

// reopen: the approval to offer "Open WhatsApp" for (never a URL: each opening asks the server for a fresh link).
type Outcome = { kind: "ok" | "error" | "pending"; text: string; reopen?: { id: string; who: string } };

// What a successful decision answer means, in words (never "sent" unless WhatsApp accepted it).
function sentWords(res: DecideOut, who: string): string {
  if (res.status !== "approved") return `Rejected. Nothing was sent to ${who}.`;
  if (isManualSent(res.sent)) return `Approved — awaiting manual send. The app sent nothing to ${who}.`;
  if (isDryRun(res.sent)) return `Approved. Dry run: nothing really went to ${who} on WhatsApp.`;
  if (isAccepted(res.sent)) return `Approved. WhatsApp accepted the message to ${who} (delivery not confirmed).`;
  if (res.sent == null) return `Approved. Nothing was sent: no recipient on file for ${who}.`;
  return "Approved. Send result not recognised; see Recent decisions.";
}

function decideErrorWords(e: unknown, who: string, approved: boolean): string {
  const msg = e instanceof Error ? e.message : String(e);
  if (e instanceof ApiError && e.status === 502) return `Approved, but not confirmed sent to ${who}: ${msg}`;
  if (e instanceof ApiError && e.status === 409) return `Already decided (maybe on WhatsApp). Nothing more was sent to ${who}.`;
  if (e instanceof ApiError && e.status === 422) return `Not approved for ${who}: ${msg}`;
  if (e instanceof ApiError && e.status === 503) return `Not decided: the server cannot do it right now (${msg}).`;
  return `Could not ${approved ? "approve" : "reject"}: ${msg}`;
}

export default function ApprovalsPage() {
  const { caps } = useCapabilities();
  const manual = caps?.outbound_mode === "manual";
  // null: mode unknown or misconfigured, so approving is off (rejecting still works).
  const cardMode: "manual" | "auto" | null = !caps || caps.outbound_mode === "invalid" ? null : manual ? "manual" : "auto";

  const list = usePoll(() => api.get<ApprovalRequest[]>("/approvals?status=pending"));
  // Every approved approval (the ones awaiting manual send must stay visible however old they are).
  const approved = usePoll(() => api.get<ApprovalRequest[]>("/approvals?status=approved"), 5000);
  // Decided approvals with their stored delivery records (newest first, a few), so a dry run, an accepted send, a
  // failed or unknown send, a manual send and a refusal are visible after the fact and after a refresh.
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
  const [reopening, setReopening] = useState(false);

  useEffect(() => {
    api
      .get<Party[]>("/parties")
      .then((ps) => setParties(Object.fromEntries(ps.map((p) => [p.id, p.name]))))
      .catch(() => {}); // fall back to showing the party id
  }, []);

  const nameOf = (id?: string | null) => (id ? parties[id] ?? id : "the owner");

  function refreshAll() {
    list.refresh();
    approved.refresh();
    decided.refresh();
  }

  // Reconcile with what is stored. A decided approval stays hidden. The card comes back only when the pending list
  // shows it is genuinely still pending; "not found" or "could not read" is never taken to mean pending.
  async function reconcile(a: ApprovalRequest, text: string): Promise<string> {
    try {
      const stored = await rereadApproval(a.id);
      if (stored) {
        // Add the stored state unless the message already says it (a refusal's reason is the API's 422 detail).
        if (!(stored.delivery_error && text.includes(stored.delivery_error))) text += ` Stored: ${approvalStateWords(stored)}.`;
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
    return text;
  }

  function start(a: ApprovalRequest, text: string) {
    setBusy((s) => new Set(s).add(a.id));
    setHidden((s) => new Set(s).add(a.id));
    setOutcome({ kind: "pending", text });
  }

  function finish(a: ApprovalRequest, o: Outcome) {
    setOutcome(o);
    setBusy((s) => {
      const n = new Set(s);
      n.delete(a.id);
      return n;
    });
    refreshAll();
  }

  // Optimistic: the card disappears at once. It comes back only if the pending list still shows the approval (for
  // example after a network error before the decision). Once decided (a 200, a 422 refusal or a 502), it never comes
  // back: approving again is not possible and nothing is resent automatically.
  async function decide(a: ApprovalRequest, approved: boolean, note: string) {
    if (approved && cardMode === "manual") return approveAndOpen(a, note);
    const who = nameOf(a.to_party_id);
    start(a, approved ? `Sending to ${who}...` : "Rejecting...");
    let text: string;
    let kind: Outcome["kind"] = "ok";
    try {
      const res = await api.post<DecideOut>(`/approvals/${encodeURIComponent(a.id)}/decide`, { approved, note: note.trim() || null });
      text = sentWords(res, who);
    } catch (e) {
      kind = "error";
      text = decideErrorWords(e, who, approved);
    }
    finish(a, { kind, text: await reconcile(a, text) });
  }

  // Assisted WhatsApp: decide once, then ask for the link once and open it at once (that fresh URL is used for this
  // attempt only, never kept). A failed link or a blocked tab never repeats the approval: "Open WhatsApp" asks the
  // server for a fresh link every time.
  async function approveAndOpen(a: ApprovalRequest, note: string) {
    const who = nameOf(a.to_party_id);
    const tab = openTabForWhatsApp(); // now, while this is still the owner's click (never on mocks)
    start(a, `Approving the message to ${who}...`);
    const r = await approveThenLink({
      decide: () => api.post<DecideOut>(`/approvals/${encodeURIComponent(a.id)}/decide`, { approved: true, note: note.trim() || null }),
      link: () => api.post<WhatsAppLinkOut>(`/approvals/${encodeURIComponent(a.id)}/whatsapp-link`),
      mock: USE_MOCKS,
    });
    let o: Outcome;
    const reopen = { id: a.id, who };
    if (r.kind === "link_ready") {
      const navigated = sendTabTo(tab, r.url);
      o = {
        kind: "ok",
        reopen,
        text:
          `Approved — awaiting manual send to ${who} (${r.link.recipient.phone_masked}). Nothing has been sent. ` +
          (navigated ? "WhatsApp is opening in a new tab" : 'Your browser did not let the app open WhatsApp: press "Open WhatsApp"') +
          `; press Send there yourself, then come back and press "I've sent it" below.`,
      };
    } else if (r.kind === "mock") {
      o = { kind: "ok", reopen, text: `Approved — awaiting manual send to ${who}. Mock data: WhatsApp was not opened (mocks have no real link). Nothing was sent.` };
    } else {
      tab?.close(); // nothing safe to show in it
      if (r.kind === "decide_failed") o = { kind: "error", text: decideErrorWords(r.error, who, true) };
      else if (r.kind === "not_manual")
        o = { kind: r.res.status === "approved" ? "ok" : "error", text: `${sentWords(r.res, who)} (The server did not answer in manual mode; no WhatsApp link was asked for.)` };
      else if (r.kind === "bad_link")
        o = { kind: "error", reopen, text: `Approved — awaiting manual send to ${who}. The server's link was not a WhatsApp link, so nothing was opened.` };
      else {
        const stored = await rereadApproval(a.id); // the record decides what the error meant
        const e = r.error;
        o = {
          kind: "error",
          reopen,
          text: `Approved, but no WhatsApp link: ${manualProblem(e instanceof ApiError ? e.status : 0, e instanceof Error ? e.message : String(e), stored)}`,
        };
      }
    }
    o.text = await reconcile(a, o.text);
    finish(a, o);
  }

  // The banner's "Open WhatsApp": a fresh link every time (openWhatsAppFresh opens the tab within this click).
  async function reopen(id: string, who: string) {
    setReopening(true);
    const r = await openWhatsAppFresh(id);
    setOutcome({ kind: r.kind === "problem" ? "error" : "ok", text: openWords(r, who), reopen: { id, who } });
    setReopening(false);
    refreshAll();
  }

  function onManualChanged(note?: ManualNote) {
    if (note) setOutcome({ kind: note.kind, text: note.text });
    refreshAll();
  }

  const pending = (list.data ?? []).filter((a) => !hidden.has(a.id));
  const awaiting = (approved.data ?? []).some((a) => a.delivery_status === "awaiting_manual_send");

  return (
    <div className="flex flex-col gap-4 max-w-3xl">
      <div>
        <h1 className="text-3xl font-bold">Approvals</h1>
        <p className="text-muted-foreground">
          Nothing goes to a supplier, transporter or buyer until you approve it.
          {manual && " In Assisted WhatsApp mode the app never sends: approving opens your own WhatsApp and you press Send."}
          {caps && !manual && ` ${modeView(caps).label}.`}
        </p>
      </div>

      {outcome && (
        <div
          role="status"
          className={
            outcome.kind === "ok"
              ? "flex flex-col gap-2 rounded-md border border-emerald-300 bg-emerald-50 px-4 py-3 text-lg text-emerald-900"
              : outcome.kind === "pending"
                ? "flex flex-col gap-2 rounded-md border border-sky-300 bg-sky-50 px-4 py-3 text-lg text-sky-900"
                : "flex flex-col gap-2 rounded-md border border-red-300 bg-red-50 px-4 py-3 text-lg text-red-900"
          }
        >
          <span className="flex items-center gap-2">
            {outcome.kind === "ok" ? (
              <CheckCircle2 className="size-6 shrink-0" />
            ) : outcome.kind === "pending" ? (
              <Loader2 className="size-6 shrink-0 animate-spin" />
            ) : (
              <XCircle className="size-6 shrink-0" />
            )}
            {outcome.text}
          </span>
          {outcome.reopen && reopenAllowed(caps, approved.data?.find((x) => x.id === outcome.reopen!.id)) && (
            <span>
              <Button
                size="sm"
                disabled={reopening}
                onClick={() => reopen(outcome.reopen!.id, outcome.reopen!.who)}
                className="bg-emerald-600 hover:bg-emerald-700 text-white"
              >
                {reopening ? <Loader2 className="animate-spin" /> : null} Open WhatsApp{USE_MOCKS ? " (mock: opens nothing)" : ""}
              </Button>
            </span>
          )}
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
          mode={cardMode}
          onDecide={(ok, note) => decide(a, ok, note)}
        />
      ))}

      {(manual || awaiting) && (
        <ManualSendList items={approved.data} error={approved.error} enabled={manual} nameOf={nameOf} onChanged={onManualChanged} />
      )}

      <section className="mt-2">
        <h2 className="mb-2 text-lg font-semibold">Recent decisions</h2>
        {decided.error && <ErrorNote message={decided.error} />}
        {decided.data && decided.data.length === 0 && <Empty>No decisions yet.</Empty>}
        {decided.data && decided.data.length > 0 && (
          <ul className="divide-y rounded-lg border bg-card">
            {decided.data.map((a) => {
              const d = deliveryLabel(a.delivery_status, a.status);
              const tone =
                a.status === "rejected"
                  ? "bg-slate-100 text-slate-800 border-slate-300"
                  : d?.tone === "ok"
                    ? "bg-emerald-100 text-emerald-800 border-emerald-300"
                    : d?.tone === "info"
                      ? "bg-sky-100 text-sky-900 border-sky-300"
                      : d?.tone === "warn"
                        ? "bg-amber-100 text-amber-900 border-amber-300"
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
