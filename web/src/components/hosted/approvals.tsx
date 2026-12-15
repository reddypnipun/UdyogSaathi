"use client";
import { useCallback, useEffect, useState } from "react";
import {
  Check,
  ClipboardCheck,
  Clock,
  ExternalLink,
  Loader2,
  RefreshCw,
  ShieldCheck,
  TriangleAlert,
  X,
} from "lucide-react";
import { safeWhatsAppUrl } from "@/lib/assisted";
import { dateTimeOf } from "@/lib/format";
import { hostedActions } from "@/lib/hosted/actions";
import { hostedClient as client } from "@/lib/hosted/runtime";
import type { Approval, Audit, Decision, Link, ManualSent, Membership, Review } from "@/lib/hosted/types";
import { cn } from "@/lib/utils";
import { auditDetail, errorText, scoped } from "./shared";

type Filter = "pending" | "approved" | "rejected" | "all";

const STATUS_BADGE: Record<string, string> = {
  pending: "h-badge-warn",
  approved: "h-badge-good",
  rejected: "h-badge-bad",
};

const ACTION_LABEL: Record<string, string> = {
  send_quote: "Quote to buyer",
  send_message: "Message to contact",
  request_rates: "Request supplier rates",
  award_order: "Award order",
};
const actionLabel = (action: string) => ACTION_LABEL[action] ?? action.replaceAll("_", " ");

export function Approvals({ member, onContacts }: { member: Membership; onContacts: () => void }) {
  const [items, setItems] = useState<Approval[]>([]);
  const [filter, setFilter] = useState<Filter>("pending");
  const [review, setReview] = useState<Review | null>(null);
  const [audit, setAudit] = useState<Audit[]>([]);
  const [link, setLink] = useState<Link | null>(null);
  const [decision, setDecision] = useState<Decision | null>(null);
  const [reported, setReported] = useState<ManualSent | null>(null);
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);
  const [loading, setLoading] = useState(true);

  const actions = hostedActions(member, review, audit);

  const refresh = useCallback(async () => {
    const epoch = client.epoch;
    const [pending, approved, rejected] = await Promise.all(
      ["pending", "approved", "rejected"].map((status) => scoped<Approval[]>("GET", `/approvals?status=${status}`))
    );
    if (client.isCurrent(epoch)) setItems([...pending, ...approved, ...rejected]);
  }, []);

  useEffect(() => {
    const timer = setTimeout(() => {
      void refresh()
        .catch((e) => setNote(errorText(e)))
        .finally(() => setLoading(false));
    }, 0);
    return () => clearTimeout(timer);
  }, [refresh]);

  const inspect = useCallback(async (id: string) => {
    setNote("");
    setReview(null);
    setLink(null);
    setDecision(null);
    setReported(null);
    const epoch = client.epoch;
    try {
      const [r, events] = await Promise.all([
        scoped<Review>("GET", `/hosted/approvals/${encodeURIComponent(id)}/review`),
        scoped<Audit[]>("GET", `/hosted/approvals/${encodeURIComponent(id)}/audit`),
      ]);
      if (client.isCurrent(epoch)) {
        setReview(r);
        setAudit(events);
      }
    } catch (err) {
      if (client.isCurrent(epoch)) setNote(errorText(err));
    }
  }, []);

  const decide = async (approved: boolean) => {
    if (!review) return;
    const id = review.approval_id;
    setBusy(true);
    setNote("");
    try {
      const result = await scoped<Decision>("POST", `/hosted/approvals/${encodeURIComponent(id)}/decide`, {
        approved,
        expected_review: review.review_revision,
        note: null,
      });
      // inspect() resets decision to null, so refresh the review/audit directly and keep the stored decision visible.
      const [r, events] = await Promise.all([
        scoped<Review>("GET", `/hosted/approvals/${encodeURIComponent(id)}/review`),
        scoped<Audit[]>("GET", `/hosted/approvals/${encodeURIComponent(id)}/audit`),
      ]);
      setReview(r);
      setAudit(events);
      setDecision(result);
      setLink(null);
      setReported(null);
      await refresh();
      setNote(
        approved
          ? member.kind === "trial"
            ? "Approved for the fictional trial. No message can be sent from this workspace."
            : "Approved. Nothing was sent by the app. Request a WhatsApp link only when ready."
          : "Rejected. Nothing was sent."
      );
    } catch (err) {
      setNote(`${errorText(err)} Review the stored state before another decision.`);
      await inspect(id);
    } finally {
      setBusy(false);
    }
  };

  const getLink = async () => {
    if (!review) return;
    setBusy(true);
    setLink(null);
    try {
      const result = await scoped<Link>("POST", `/hosted/approvals/${encodeURIComponent(review.approval_id)}/whatsapp-link`);
      if (!safeWhatsAppUrl(result.url)) throw new Error("Unexpected link destination; nothing was opened.");
      setLink(result);
      setAudit(await scoped<Audit[]>("GET", `/hosted/approvals/${encodeURIComponent(review.approval_id)}/audit`));
      setNote("Link prepared. Opening it is a separate owner action and does not prove sending.");
    } catch (err) {
      setNote(`${errorText(err)} Authorization may have been invalidated; review again.`);
      await inspect(review.approval_id);
    } finally {
      setBusy(false);
    }
  };

  const confirm = async () => {
    if (!review) return;
    setBusy(true);
    try {
      const result = await scoped<ManualSent>("POST", `/hosted/approvals/${encodeURIComponent(review.approval_id)}/manual-sent`);
      setReported(result);
      setLink(null);
      setNote(
        result.after_invalidation
          ? "Owner reported sending after authorization was invalidated. This is recorded, not provider verified."
          : "Owner reported sending. Provider delivery is not verified."
      );
      await refresh();
    } catch (err) {
      setNote(errorText(err));
    } finally {
      setBusy(false);
    }
  };

  const visible = items.filter((item) => filter === "all" || item.status === filter);

  return (
    <div className="space-y-6">
      <header className="flex flex-wrap items-end justify-between gap-3">
        <div className="space-y-1.5">
          <p className="h-kicker">Owner decision desk</p>
          <h1 className="h-title">Approvals</h1>
          <p className="h-subtitle">
            Review the exact recipient and message. Approval never sends it — WhatsApp must be opened and sent by you.
          </p>
        </div>
        <button
          type="button"
          className="h-btn h-btn-outline"
          disabled={loading}
          onClick={() => {
            setLoading(true);
            void refresh()
              .catch((e) => setNote(errorText(e)))
              .finally(() => setLoading(false));
          }}
        >
          <RefreshCw className={cn("size-4", loading && "animate-spin")} aria-hidden /> Refresh approvals
        </button>
      </header>

      {member.kind === "trial" && (
        <p className="h-notice flex gap-2">
          <TriangleAlert className="mt-0.5 size-4 shrink-0" aria-hidden />
          <span>Fictional trial: review and approve quotations here. WhatsApp sending is unavailable.</span>
        </p>
      )}

      {note && (
        <p role="status" className="h-info-note">
          {note}
        </p>
      )}

      <div className="flex flex-wrap gap-2" role="group" aria-label="Filter approvals by status">
        {(["pending", "approved", "rejected", "all"] as Filter[]).map((value) => (
          <button
            key={value}
            type="button"
            className="h-chip-filter"
            aria-pressed={filter === value}
            onClick={() => setFilter(value)}
          >
            {value === "all" ? "All" : value === "pending" ? "Pending" : value === "approved" ? "Approved" : "Rejected"}
            <span className="h-tabular opacity-70">
              {value === "all" ? items.length : items.filter((i) => i.status === value).length}
            </span>
          </button>
        ))}
      </div>

      <div className="grid gap-5 lg:grid-cols-[minmax(0,0.9fr)_minmax(0,1.3fr)]">
        <section className="h-card space-y-3 p-4 sm:p-5" aria-labelledby="approval-list-title">
          <h2 id="approval-list-title" className="text-lg font-bold text-[var(--h-navy)]">
            Review queue
          </h2>
          {loading && items.length === 0 ? (
            <p role="status" className="h-help flex items-center gap-2">
              <Loader2 className="size-4 animate-spin" aria-hidden /> Loading approvals…
            </p>
          ) : visible.length === 0 ? (
            <p className="h-card-quiet p-4 text-sm text-[var(--h-ink-soft)]">No approvals in this list.</p>
          ) : (
            <ul className="space-y-2">
              {visible.map((item) => (
                <li key={item.id}>
                  <button
                    type="button"
                    className={cn(
                      "h-card-quiet block w-full p-3 text-left transition-colors hover:bg-[var(--h-paper-muted)]",
                      review?.approval_id === item.id && "border-[var(--h-steel)] bg-[var(--h-steel-soft)]"
                    )}
                    aria-pressed={review?.approval_id === item.id}
                    onClick={() => void inspect(item.id)}
                  >
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="text-sm font-bold text-[var(--h-navy)]">{actionLabel(item.action)}</span>
                      <span className={cn("h-badge", STATUS_BADGE[item.status] ?? "h-badge-neutral")}>{item.status}</span>
                      {item.delivery_status && <span className="h-badge h-badge-neutral">{item.delivery_status}</span>}
                    </div>
                    <p className="mt-1.5 line-clamp-2 text-sm text-[var(--h-ink-soft)]">{item.preview_text}</p>
                    <p className="h-help mt-1">
                      {item.decided_at ? `Decided ${dateTimeOf(item.decided_at)} · ` : ""}No delivery proof from the app
                    </p>
                  </button>
                </li>
              ))}
            </ul>
          )}
        </section>

        <section aria-labelledby="review-title" className="min-w-0">
          {!review ? (
            <div className="h-card border-dashed p-6 text-sm text-[var(--h-ink-soft)]">
              <ClipboardCheck className="mb-2 size-6 text-[var(--h-steel)]" aria-hidden />
              <p className="font-semibold text-[var(--h-navy)]">Choose an approval to review</p>
              <p className="mt-1">The exact recipient, message and guardrail status will appear here before you decide.</p>
            </div>
          ) : (
            <article className="h-slip h-rise space-y-4 p-4 sm:p-6">
              <header className="flex flex-wrap items-start justify-between gap-2">
                <div>
                  <p className="h-kicker">Exact review slip</p>
                  <h2 id="review-title" className="mt-0.5 text-xl font-bold text-[var(--h-navy)]">
                    {actionLabel(review.action)}
                  </h2>
                  <p className="h-mono mt-0.5 text-[0.68rem] text-[var(--h-ink-soft)]">{review.approval_id}</p>
                </div>
                <span className={cn("h-badge", STATUS_BADGE[review.status] ?? "h-badge-neutral")}>{review.status}</span>
              </header>

              <dl className="grid gap-3 sm:grid-cols-2">
                <div className="h-card-quiet p-3">
                  <dt className="h-kicker">Recipient</dt>
                  <dd className="mt-1 text-sm font-semibold">
                    {review.recipient ? `${review.recipient.name}${review.recipient.phone ? ` (${review.recipient.phone})` : ""}` : "None on file"}
                  </dd>
                </div>
                <div className="h-card-quiet p-3">
                  <dt className="h-kicker">Recipient permission</dt>
                  <dd className="mt-1 text-sm font-semibold">
                    {member.kind === "trial" ? "Not needed for fictional approval" : review.recipient_permission ? "Owner attested" : "Not attested"} ·{" "}
                    <span className="font-normal text-[var(--h-ink-soft)]">{member.kind === "trial" ? "sending is disabled" : "not independent verification"}</span>
                  </dd>
                </div>
              </dl>

              <div>
                <h3 className="h-label">{member.kind === "trial" ? "Fictional message preview" : "Exact message to be sent"}</h3>
                <p className="h-slip-message">{review.preview_text}</p>
              </div>

              <p
                className={cn(
                  "flex items-start gap-2 rounded-lg border p-3 text-sm",
                  review.can_approve
                    ? "border-[var(--h-success-line)] bg-[var(--h-success-bg)] text-[var(--h-success)]"
                    : "border-[var(--h-warn-line)] bg-[var(--h-warn-bg)] text-[var(--h-warn)]"
                )}
                role="status"
              >
                {review.can_approve ? (
                  <ShieldCheck className="mt-0.5 size-4 shrink-0" aria-hidden />
                ) : (
                  <TriangleAlert className="mt-0.5 size-4 shrink-0" aria-hidden />
                )}
                <span>
                  Guardrail: {review.can_approve ? "ready for owner decision" : (review.refusal ?? "not ready")}. Approval
                  never sends anything by itself.
                </span>
              </p>

              {review.refusal === "recipient permission required" && (
                <button type="button" className="h-btn h-btn-outline" onClick={onContacts}>
                  Open contacts to attest permission
                </button>
              )}

              {review.status === "pending" && (
                <div className="flex flex-wrap gap-2">
                  <button
                    type="button"
                    className="h-btn h-btn-primary"
                    disabled={busy || !actions.approve}
                    onClick={() => void decide(true)}
                  >
                    {busy ? <Loader2 className="size-4 animate-spin" aria-hidden /> : <Check className="size-4" aria-hidden />}
                    Approve reviewed revision
                  </button>
                  <button
                    type="button"
                    className="h-btn h-btn-danger"
                    disabled={busy || !actions.reject}
                    onClick={() => void decide(false)}
                  >
                    <X className="size-4" aria-hidden /> Reject
                  </button>
                </div>
              )}

              {actions.requestLink && (
                <div className="space-y-3 border-t border-dashed border-[var(--h-line)] pt-4">
                  <h3 className="text-sm font-bold text-[var(--h-navy)]">Send it yourself in WhatsApp</h3>
                  <p className="h-help">The app sends nothing. Request a fresh link, open WhatsApp, press Send yourself.</p>
                  <div className="flex flex-wrap gap-2">
                    <button type="button" className="h-btn h-btn-outline" disabled={busy} onClick={() => void getLink()}>
                      <ExternalLink className="size-4" aria-hidden /> Request WhatsApp link
                    </button>
                    {actions.reportSent && (
                      <button type="button" className="h-btn h-btn-brass" disabled={busy} onClick={() => void confirm()}>
                        <Check className="size-4" aria-hidden /> I sent it in WhatsApp
                      </button>
                    )}
                  </div>
                  {link && (
                    <div className="h-card-quiet space-y-2 border-[var(--h-info-line)] bg-[var(--h-info-bg)] p-3">
                      <p className="text-sm font-semibold">
                        To {link.recipient.name} ({link.recipient.phone_masked}) — the app has sent nothing.
                      </p>
                      <button
                        type="button"
                        className="h-btn h-btn-primary h-btn-sm"
                        onClick={() => {
                          const url = safeWhatsAppUrl(link.url);
                          setLink(null);
                          if (url) window.open(url, "_blank", "noopener,noreferrer");
                        }}
                      >
                        <ExternalLink className="size-4" aria-hidden /> Open WhatsApp
                      </button>
                      <p className="h-help">Opening the link does not prove the message was sent. Request a fresh link for another opening.</p>
                    </div>
                  )}
                  {!link && <p className="h-help">Only report sending after you have pressed Send yourself.</p>}
                </div>
              )}

              {decision && (
                <p className="h-info-note" role="status">
                  Decision recorded: <strong>{decision.status}</strong>
                  {decision.delivery_status ? ` · ${decision.delivery_status}` : " · no delivery"} · provider verified: no.
                </p>
              )}
              {reported && (
                <p className="h-info-note" role="status">
                  Your report is stored: <strong>{reported.delivery_status}</strong> · provider verified: no.
                  {reported.after_invalidation ? " Reported after authorization was invalidated." : ""}
                </p>
              )}

              <div>
                <h3 className="h-label flex items-center gap-1.5">
                  <Clock className="size-4" aria-hidden /> Audit trail
                </h3>
                {audit.length === 0 ? (
                  <p className="h-help">No audit events.</p>
                ) : (
                  <ol className="space-y-1.5">
                    {audit.map((event, i) => (
                      <li key={i} className="h-card-quiet px-3 py-2 text-xs">
                        <span className="font-semibold text-[var(--h-navy)]">{event.event}</span>{" "}
                        <span className="text-[var(--h-ink-soft)]">
                          · {dateTimeOf(event.at)} · {event.actor}
                        </span>
                        {auditDetail(event.detail) && (
                          <span className="h-mono block text-[var(--h-ink-soft)]">{auditDetail(event.detail)}</span>
                        )}
                      </li>
                    ))}
                  </ol>
                )}
              </div>
            </article>
          )}
        </section>
      </div>
    </div>
  );
}
