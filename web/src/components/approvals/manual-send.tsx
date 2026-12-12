"use client";
// Assisted WhatsApp: approved messages that wait for the owner to send them from their own WhatsApp.
// - Open WhatsApp: every click asks POST /approvals/{id}/whatsapp-link afresh (the server re-checks the message each
//   time) and opens that URL in a tab opened at the click. No URL is ever kept in state or rendered as a link, so an
//   earlier link can never be reopened from here. Opening it claims nothing: the record stays "awaiting manual send".
// - I've sent it: only after the owner confirms they pressed Send in WhatsApp; POST /approvals/{id}/manual-sent.
// On mock data nothing is opened (the mock has no real link).
import { useState } from "react";
import { CheckCheck, Loader2, MessageCircle } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Empty, ErrorNote } from "@/components/state";
import { ApiError, USE_MOCKS, api } from "@/lib/api";
import { type OpenResult, manualProblem, openFreshLink } from "@/lib/assisted";
import { dateTimeOf } from "@/lib/format";
import type { ApprovalRequest, ManualSentOut, WhatsAppLinkOut } from "@/lib/types";

/** Open a blank tab NOW, while the click still counts as the owner's gesture (popup blockers allow it), and cut its
 *  link back to this page. Null when the browser blocked it (the owner can simply press Open WhatsApp again). */
export function openTabForWhatsApp(): Window | null {
  if (USE_MOCKS) return null; // mocks never open anything
  const w = window.open("", "_blank");
  if (w) {
    try {
      w.opener = null;
    } catch {
      /* some browsers do not allow it; the tab still only ever goes to wa.me */
    }
  }
  return w;
}

/** The stored approval, read again (null if it could not be read). */
export async function rereadApproval(id: string): Promise<ApprovalRequest | null> {
  try {
    for (const status of ["approved", "rejected"]) {
      const a = (await api.get<ApprovalRequest[]>(`/approvals?status=${status}`)).find((x) => x.id === id);
      if (a) return a;
    }
  } catch {
    /* not readable: the caller says so */
  }
  return null;
}

export const errorOf = (e: unknown) => ({
  status: e instanceof ApiError ? e.status : 0,
  detail: e instanceof Error ? e.message : String(e),
});

/** Call from a click handler (the tab is opened synchronously inside): a fresh link, then open it. */
export function openWhatsAppFresh(approvalId: string): Promise<OpenResult> {
  return openFreshLink({
    mock: USE_MOCKS,
    openTab: openTabForWhatsApp,
    link: () => api.post<WhatsAppLinkOut>(`/approvals/${encodeURIComponent(approvalId)}/whatsapp-link`),
    reread: () => rereadApproval(approvalId),
    errorOf,
  });
}

/** Words for an opening attempt; never says anything was sent. */
export function openWords(r: OpenResult, who: string): string {
  if (r.kind === "problem") return r.text;
  if (r.kind === "mock") return `Mock data: WhatsApp was not opened (mocks have no real link). Nothing was sent to ${who}.`;
  return r.navigated
    ? `WhatsApp is opening in a new tab for ${who} (${r.masked}). Press Send there yourself; nothing has been sent yet.`
    : `Your browser did not let the app open WhatsApp for ${who}. Press "Open WhatsApp" again (allow pop-ups for this page if it keeps happening).`;
}

/** A result for the page's status line (it outlives the row, which disappears once the record moves on). */
export type ManualNote = { kind: "ok" | "error"; text: string };

export function ManualSendList({
  items,
  error,
  enabled,
  nameOf,
  onChanged,
}: {
  items: ApprovalRequest[] | undefined;
  error: string | null;
  enabled: boolean; // manual mode known: else nothing can be opened or confirmed from here
  nameOf: (id?: string | null) => string;
  onChanged: (note?: ManualNote) => void;
}) {
  const waiting = (items ?? []).filter((a) => a.status === "approved" && a.delivery_status === "awaiting_manual_send");
  return (
    <section className="flex flex-col gap-2">
      <h2 className="text-lg font-semibold">Waiting for you to send on WhatsApp</h2>
      <p className="text-sm text-muted-foreground">
        Approved, but not sent: the app sends nothing. Open WhatsApp, press Send there, then mark it here.
        {!enabled && " (Off while the server is not in Assisted WhatsApp mode or its mode is unknown.)"}
      </p>
      {error && <ErrorNote message={items ? `Not refreshed: ${error}` : error} />}
      {items && waiting.length === 0 && <Empty>Nothing waiting to be sent.</Empty>}
      {waiting.map((a) => (
        <ManualSendRow key={a.id} approval={a} enabled={enabled} toName={nameOf(a.to_party_id)} onChanged={onChanged} />
      ))}
    </section>
  );
}

function ManualSendRow({
  approval,
  enabled,
  toName,
  onChanged,
}: {
  approval: ApprovalRequest;
  enabled: boolean;
  toName: string;
  onChanged: (note?: ManualNote) => void;
}) {
  const [busy, setBusy] = useState<"link" | "sent" | null>(null);
  const [note, setNote] = useState<{ bad: boolean; text: string } | null>(null);
  const [confirming, setConfirming] = useState(false);

  async function open() {
    setBusy("link");
    setNote(null);
    const r = await openWhatsAppFresh(approval.id); // the tab is opened synchronously in here
    const text = openWords(r, toName);
    setNote({ bad: r.kind === "problem", text });
    if (r.kind === "problem") onChanged({ kind: "error", text: `${approval.id} to ${toName}: ${text}` });
    setBusy(null);
  }

  async function markSent() {
    setBusy("sent");
    setNote(null);
    let out: ManualNote;
    try {
      await api.post<ManualSentOut>(`/approvals/${encodeURIComponent(approval.id)}/manual-sent`);
      setConfirming(false);
      out = { kind: "ok", text: `Marked as sent to ${toName}: recorded as your confirmation, not verified by the app.` };
    } catch (e) {
      const { status, detail } = errorOf(e);
      const p = manualProblem(status, detail, await rereadApproval(approval.id));
      setNote({ bad: true, text: p });
      out = { kind: "error", text: `${approval.id} to ${toName}: ${p}` };
    }
    setBusy(null);
    onChanged(out);
  }

  return (
    <div className="flex flex-col gap-2 rounded-lg border bg-card px-4 py-3">
      <div className="flex flex-wrap items-center gap-2">
        <MessageCircle className="size-5 text-emerald-700" />
        <span className="font-semibold">To {toName}</span>
        <span className="text-sm text-muted-foreground">
          {approval.id} · approved {approval.decided_at ? dateTimeOf(approval.decided_at) : ""}
        </span>
        <Badge variant="outline" className="whitespace-normal text-sm bg-amber-100 text-amber-900 border-amber-300">
          Approved — awaiting manual send
        </Badge>
      </div>
      <div className="max-w-xl rounded-lg bg-[#d9fdd3] px-3 py-2 shadow-sm whitespace-pre-wrap text-base">{approval.preview_text}</div>
      <div className="flex flex-wrap items-center gap-2">
        <Button size="sm" variant="outline" disabled={!enabled || busy !== null} onClick={open}>
          {busy === "link" ? <Loader2 className="animate-spin" /> : <MessageCircle />} Open WhatsApp
          {USE_MOCKS ? " (mock: opens nothing)" : ""}
        </Button>
        {!confirming && (
          <Button size="sm" variant="outline" disabled={!enabled || busy !== null} onClick={() => setConfirming(true)}>
            <CheckCheck /> I&apos;ve sent it
          </Button>
        )}
      </div>
      {confirming && (
        <div role="alert" className="flex flex-col gap-2 rounded-md border border-amber-300 bg-amber-50 px-3 py-2 text-sm text-amber-900">
          <span>
            Confirm only if <strong>you pressed Send in WhatsApp</strong> for this exact message to {toName}. The app cannot check
            this: it is recorded as your confirmation, not as verified delivery.
          </span>
          <div className="flex gap-2">
            <Button size="sm" disabled={!enabled || busy !== null} onClick={markSent} className="bg-emerald-600 hover:bg-emerald-700 text-white">
              {busy === "sent" ? <Loader2 className="animate-spin" /> : <CheckCheck />} Yes, I pressed Send
            </Button>
            <Button size="sm" variant="outline" disabled={busy !== null} onClick={() => setConfirming(false)}>
              Cancel
            </Button>
          </div>
        </div>
      )}
      {note && (note.bad ? <ErrorNote message={note.text} /> : <p className="text-sm text-emerald-900">{note.text}</p>)}
    </div>
  );
}
