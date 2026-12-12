"use client";
// One form for both Assisted WhatsApp inputs, kept visibly apart:
// - "import": a written WhatsApp message a supplier, transporter or buyer sent the owner, pasted with its sender.
//   POST /assisted/import. The agent treats it as that party's words (untrusted).
// - "instruction": the owner's own instruction to the agent. POST /owner/instruction (the server knows who the owner
//   is; nothing here names them). Anything for a supplier or buyer still waits for the owner's approval.
// Each new submission gets its own request_id; an ambiguous one is retried only as it was (same text, sender and id).
// That retry state lives only in this page's memory (business messages are never stored in the browser): refreshing
// or closing the page loses it. So while an outcome is unresolved, Agent activity links open in a new tab.
import { useEffect, useState } from "react";
import Link from "next/link";
import { AlertTriangle, CheckCircle2, Clock, Loader2, MessageSquareText, Mic, RotateCcw, Send, ShieldAlert, XCircle } from "lucide-react";
import { VoiceNoteForm } from "@/components/assisted/voice-note-form";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Textarea } from "@/components/ui/textarea";
import { ApiError, api } from "@/lib/api";
import {
  type Retryable,
  RUN_WORDS,
  type SubmitOutcome,
  classifySubmit,
  nextSubmission,
  retryableAfter,
  samePayloadContent,
} from "@/lib/assisted";
import type { Party, PartyType, SubmitOut } from "@/lib/types";
import { cn } from "@/lib/utils";

const ROLE: Partial<Record<PartyType, string>> = { buyer: "Buyer", supplier: "Supplier", transporter: "Transporter" };
const TEXT_MAX = 4096; // the API's bound for one message
const NEW_TAB = { target: "_blank", rel: "noopener noreferrer" } as const; // keeps this page's retry state

type Kind = "import" | "instruction";
const COPY: Record<Kind, { title: string; path: string; button: string; placeholder: string }> = {
  import: {
    title: "Import WhatsApp message",
    path: "/assisted/import",
    button: "Process message",
    placeholder: "Paste the message exactly as it arrived on WhatsApp",
  },
  instruction: {
    title: "Instruct the agent",
    path: "/owner/instruction",
    button: "Send to the agent",
    placeholder: "e.g. Ask Sharma and Gupta for today's MS angle rate · Draft the quote for enq_12 at Rs 128 a piece",
  },
};

export type Shown = { tone: "ok" | "warn" | "bad" | "info"; text: string; runId?: string };

export function show(outcome: SubmitOutcome, kind: Kind | "voice"): Shown {
  const what = kind === "import" ? "Message" : kind === "voice" ? "Voice note" : "Instruction";
  switch (outcome.kind) {
    case "done": {
      const again = outcome.out.replayed ? " (This is the earlier answer for the same submission: it was not processed again.)" : "";
      const tone = outcome.run === "processed" || outcome.run === "waiting_approval" ? "ok" : outcome.run === "unknown" ? "info" : "bad";
      return { tone, text: `${what} received. ${RUN_WORDS[outcome.run]}${again}`, runId: outcome.out.run_id };
    }
    case "ambiguous":
      return { tone: "warn", text: `Outcome unknown. ${outcome.message} A server restart forgets this protection: check Agent activity first.` };
    case "in_progress":
      return { tone: "info", text: `${outcome.message} Retry later with the same ${what.toLowerCase()} to get its result.` };
    case "not_started":
      return { tone: "warn", text: outcome.message };
    case "processing_failed":
      return { tone: "bad", text: `${outcome.message}` };
    case "id_conflict":
    case "invalid":
    case "off":
      return { tone: "bad", text: outcome.message };
  }
}

/** The result of a submission, with Agent activity links (in a new tab while a retry is pending, so the pending
 *  submission's details on this page are kept). */
export function OutcomeNote({ shown, busy, pending }: { shown: Shown; busy: boolean; pending: boolean }) {
  const Icon = shown.tone === "ok" ? CheckCircle2 : shown.tone === "bad" ? XCircle : shown.tone === "warn" ? AlertTriangle : busy ? Loader2 : Clock;
  return (
    <div
      role="status"
      className={cn(
        "flex items-start gap-2 rounded-md border px-3 py-2 text-base",
        shown.tone === "ok" && "border-emerald-300 bg-emerald-50 text-emerald-900",
        shown.tone === "info" && "border-sky-300 bg-sky-50 text-sky-900",
        shown.tone === "warn" && "border-amber-300 bg-amber-50 text-amber-900",
        shown.tone === "bad" && "border-red-300 bg-red-50 text-red-900"
      )}
    >
      <Icon className={cn("mt-1 size-5 shrink-0", busy && "animate-spin")} />
      <span>
        {shown.text}{" "}
        {shown.runId && (
          <Link className="underline font-medium" href={`/activity?run=${encodeURIComponent(shown.runId)}`} {...(pending ? NEW_TAB : {})}>
            See what the agent did{pending ? " (new tab)" : ""}
          </Link>
        )}
        {!shown.runId && !busy && shown.tone !== "ok" && (
          <Link className="underline" href="/activity" {...(pending ? NEW_TAB : {})}>
            Agent activity{pending ? " (new tab)" : ""}
          </Link>
        )}
      </span>
    </div>
  );
}

/** The earlier submission needs care before anything new is sent: check Agent activity first. */
export function CheckFirst({
  why,
  onRestore,
  onSendNew,
}: {
  why: Retryable<unknown>["why"];
  onRestore?: () => void;
  onSendNew: () => void;
}) {
  return (
    <div role="alert" className="flex flex-col gap-2 rounded-md border border-amber-300 bg-amber-50 px-3 py-2 text-sm text-amber-900">
      <span className="flex items-start gap-2">
        <ShieldAlert className="mt-0.5 size-4 shrink-0" />
        {why === "failed"
          ? "The earlier submission failed while it was processed and may already have done part of the work."
          : "The earlier submission's outcome is unknown: the agent may already have processed it."}{" "}
        Check Agent activity before sending anything new, or it may be processed twice.
      </span>
      <div className="flex flex-wrap gap-2">
        <Button asChild size="sm" variant="outline">
          <Link href="/activity" {...NEW_TAB}>
            Open Agent activity (new tab)
          </Link>
        </Button>
        {why !== "failed" && onRestore && (
          <Button size="sm" variant="outline" onClick={onRestore}>
            <RotateCcw /> Put the earlier one back
          </Button>
        )}
        <Button size="sm" variant="outline" onClick={onSendNew}>
          I checked: send this as a new one
        </Button>
      </div>
    </div>
  );
}

/** The sender picker shared by the text and voice-note imports: suppliers, transporters and buyers only. */
export function SenderSelect({
  id,
  parties,
  partyError,
  value,
  disabled,
  onChange,
}: {
  id: string;
  parties: Party[] | null;
  partyError: string | null;
  value: string;
  disabled: boolean;
  onChange: (v: string) => void;
}) {
  return (
    <>
      <label htmlFor={id} className="text-sm font-medium">
        Who sent it?
      </label>
      {partyError && <p className="text-sm text-red-700">Could not load the party book: {partyError}</p>}
      <select
        id={id}
        className="rounded-md border bg-background px-3 py-2 text-base"
        value={value}
        disabled={disabled || !parties}
        onChange={(e) => onChange(e.target.value)}
      >
        <option value="">{parties ? "Pick the sender" : "Loading parties..."}</option>
        {(parties ?? []).map((p) => (
          <option key={p.id} value={p.id}>
            {p.name} ({ROLE[p.type] ?? p.type})
          </option>
        ))}
      </select>
    </>
  );
}

export function MessageForm({ kind, enabled, audio = false }: { kind: Kind; enabled: boolean; audio?: boolean }) {
  const copy = COPY[kind];
  const [parties, setParties] = useState<Party[] | null>(null);
  const [partyError, setPartyError] = useState<string | null>(null);
  const [partyId, setPartyId] = useState("");
  const [source, setSource] = useState<"text" | "voice">("text");
  // Once offered, the voice-note form stays mounted (only disabled) if capabilities briefly fail, so a pending
  // retry's File, sender and id are not lost.
  const [audioSeen, setAudioSeen] = useState(false);
  if (audio && !audioSeen) setAudioSeen(true);
  const voice = kind === "import" && audioSeen && source === "voice";
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);
  const [pending, setPending] = useState<Retryable | null>(null); // in memory only; never stored
  const [askNew, setAskNew] = useState(false);
  const [shown, setShown] = useState<Shown | null>(null);

  useEffect(() => {
    if (kind !== "import") return;
    api
      .get<Party[]>("/parties")
      .then((ps) => setParties(ps.filter((p) => p.type === "buyer" || p.type === "supplier" || p.type === "transporter")))
      .catch((e) => setPartyError(e instanceof Error ? e.message : String(e)));
  }, [kind]);

  const form = kind === "import" ? { party_id: partyId, text } : { text };
  const ready = enabled && !busy && text.trim() !== "" && text.length <= TEXT_MAX && (kind === "instruction" || partyId !== "");
  const retrySame = pending && pending.why !== "failed" && samePayloadContent(pending.payload, form);

  async function submit(confirmedNew = false) {
    const next = nextSubmission(pending, form, () => crypto.randomUUID(), confirmedNew);
    if ("needsConfirm" in next) {
      setAskNew(true);
      return;
    }
    setAskNew(false);
    setBusy(true);
    setShown({ tone: "info", text: "The agent is working on it. This usually takes 10 to 45 seconds; keep this page open." });
    let outcome: SubmitOutcome;
    try {
      const out = await api.postLong<SubmitOut>(copy.path, next.payload);
      outcome = classifySubmit({ ok: true, out });
    } catch (e) {
      const status = e instanceof ApiError ? e.status : 0;
      outcome = classifySubmit({ ok: false, status, detail: e instanceof Error ? e.message : String(e) });
    }
    const left = retryableAfter(outcome, next.payload);
    setPending(left);
    setShown(show(outcome, kind));
    if (outcome.kind === "done" && !left) setText(""); // a finished message is never sent again by accident
    setBusy(false);
  }

  function restore() {
    if (!pending) return;
    setText(pending.payload.text);
    if (pending.payload.party_id !== undefined) setPartyId(pending.payload.party_id);
    setAskNew(false);
  }

  return (
    <Card className="gap-4">
      <CardHeader>
        <CardTitle className="text-xl">{copy.title}</CardTitle>
        {kind === "import" && audioSeen && (
          <div role="tablist" aria-label="What did you receive?" className="flex gap-2">
            {(["text", "voice"] as const).map((s) => (
              <Button
                key={s}
                role="tab"
                aria-selected={source === s}
                size="sm"
                variant={source === s ? "default" : "outline"}
                onClick={() => setSource(s)}
              >
                {s === "text" ? <MessageSquareText /> : <Mic />} {s === "text" ? "Text" : "Voice note"}
              </Button>
            ))}
          </div>
        )}
        {kind === "import" ? (
          <p className={cn("text-sm text-muted-foreground", voice && "hidden")}>
            For a <strong>written</strong> WhatsApp message you received <strong>today</strong> from a supplier, transporter or buyer.
            Source: imported by you from your own WhatsApp, not verified by WhatsApp. The agent reads it as that party&apos;s words.
            {audioSeen ? " Photos cannot be imported yet." : " Voice notes and photos cannot be imported yet."}
          </p>
        ) : (
          <p className="text-sm text-muted-foreground">
            Your own instruction to the agent: this is not a WhatsApp message and goes to nobody else. Anything the agent prepares
            for a supplier, transporter or buyer still waits for your approval.
          </p>
        )}
      </CardHeader>
      {kind === "import" && audioSeen && (
        // kept mounted while hidden: a pending voice-note retry (its File, sender and id) survives switching tabs
        <CardContent className={cn("flex flex-col gap-3", !voice && "hidden")}>
          <VoiceNoteForm enabled={enabled && audio} parties={parties} partyError={partyError} partyId={partyId} setPartyId={setPartyId} />
        </CardContent>
      )}
      <CardContent className={cn("flex flex-col gap-3", voice && "hidden")}>
        {kind === "import" && (
          <SenderSelect
            id="import-party"
            parties={parties}
            partyError={partyError}
            value={partyId}
            disabled={busy}
            onChange={setPartyId}
          />
        )}
        <Textarea
          aria-label={kind === "import" ? "WhatsApp message text" : "Instruction to the agent"}
          placeholder={copy.placeholder}
          value={text}
          disabled={busy}
          onChange={(e) => setText(e.target.value)}
          className="min-h-28 text-base"
        />
        {text.length > TEXT_MAX && <p className="text-sm text-red-700">Too long: at most {TEXT_MAX} characters.</p>}

        {askNew && pending && <CheckFirst why={pending.why} onRestore={restore} onSendNew={() => submit(true)} />}

        <div className="flex flex-wrap gap-2">
          <Button size="lg" disabled={!ready} onClick={() => submit(false)}>
            {busy ? <Loader2 className="animate-spin" /> : retrySame ? <RotateCcw /> : <Send />}
            {busy ? "Processing..." : retrySame ? "Retry the same submission" : copy.button}
          </Button>
        </div>
        {!enabled && <p className="text-sm text-muted-foreground">Not available in the server&apos;s current mode.</p>}
        {pending && (
          <p className="text-sm text-muted-foreground">
            The earlier submission&apos;s retry details are kept only on this page: refreshing or closing it loses them. Agent
            activity links here open in a new tab.
          </p>
        )}

        {shown && <OutcomeNote shown={shown} busy={busy} pending={!!pending} />}
      </CardContent>
    </Card>
  );
}
