"use client";
// Import a WhatsApp voice note (batch 4): the owner saves it from their own WhatsApp, picks its sender and uploads it.
// POST /assisted/import-audio: the server transcribes it with the real speech-to-text provider (Groq) and the agent
// reads the transcript as that party's SPOKEN words (never a written quote). Shown only when GET /capabilities says
// audio_import (never in mock mode: there is no fake transcript here).
// The file, its sender and its request id stay in this page's memory only (never in browser storage); a retry sends
// the very same File under the same id. Refreshing or closing the page loses that retry state.
import { useRef, useState } from "react";
import { FileAudio, Loader2, RotateCcw, Upload } from "lucide-react";
import { Button } from "@/components/ui/button";
import { CheckFirst, OutcomeNote, SenderSelect, type Shown, show } from "@/components/assisted/message-form";
import { ApiError, api } from "@/lib/api";
import {
  AUDIO_ACCEPT,
  type AudioPayload,
  type Retryable,
  type SubmitOutcome,
  audioFileProblem,
  classifySubmit,
  fileSize,
  nextAudioSubmission,
  retryableAfter,
} from "@/lib/assisted";
import type { AudioSubmitOut, Party } from "@/lib/types";

export function VoiceNoteForm({
  enabled,
  parties,
  partyError,
  partyId,
  setPartyId,
}: {
  enabled: boolean;
  parties: Party[] | null;
  partyError: string | null;
  partyId: string;
  setPartyId: (v: string) => void;
}) {
  const [file, setFile] = useState<File | null>(null);
  const [busy, setBusy] = useState(false);
  const [pending, setPending] = useState<Retryable<AudioPayload<File>> | null>(null); // in memory only
  const [askNew, setAskNew] = useState(false);
  const [shown, setShown] = useState<Shown | null>(null);
  const [heard, setHeard] = useState<string | null>(null);
  const input = useRef<HTMLInputElement>(null);

  const problem = file ? audioFileProblem(file) : null;
  const ready = enabled && !busy && file !== null && !problem && partyId !== "";
  const retrySame = pending !== null && pending.why !== "failed" && pending.payload.file === file && pending.payload.party_id === partyId;

  async function submit(confirmedNew = false) {
    if (!file) return;
    const next = nextAudioSubmission(pending, { party_id: partyId, file }, () => crypto.randomUUID(), confirmedNew);
    if ("needsConfirm" in next) {
      setAskNew(true);
      return;
    }
    setAskNew(false);
    setBusy(true);
    setHeard(null);
    setShown({ tone: "info", text: "Transcribing the voice note, then the agent reads it. This can take up to a minute or two; keep this page open." });
    let outcome: SubmitOutcome;
    try {
      const out = await api.postAudio<AudioSubmitOut>(next.payload.party_id, next.payload.request_id, next.payload.file);
      outcome = classifySubmit({ ok: true, out });
      setHeard(out.transcript);
    } catch (e) {
      const status = e instanceof ApiError ? e.status : 0;
      outcome = classifySubmit({ ok: false, status, detail: e instanceof Error ? e.message : String(e) }, { audio: true });
    }
    const left = retryableAfter(outcome, next.payload);
    setPending(left);
    setShown(show(outcome, "voice"));
    if (outcome.kind === "done" && !left) {
      setFile(null); // a finished voice note is never sent again by accident
      if (input.current) input.current.value = "";
    }
    setBusy(false);
  }

  function restore() {
    if (!pending) return;
    setFile(pending.payload.file); // the very same File object, so a retry is the same submission
    setPartyId(pending.payload.party_id);
    if (input.current) input.current.value = "";
    setAskNew(false);
  }

  return (
    <>
      <p className="text-sm text-muted-foreground">
        For a WhatsApp <strong>voice note</strong> you received <strong>today</strong> from a supplier, transporter or buyer: save it
        from your WhatsApp and choose the file. Source: imported by you, not verified by WhatsApp, and <strong>spoken</strong>, so a
        rate in it is never treated as a written quote.
      </p>
      <ul className="list-disc pl-5 text-sm text-muted-foreground">
        <li>The audio is sent to Groq for speech-to-text; the transcript then goes to the AI agent, as a typed message would.</li>
        <li>
          Transcription can be wrong, especially <strong>prices, quantities and steel terms</strong>. Check what was heard, and check
          every rate the agent reads before you confirm it.
        </li>
      </ul>
      <SenderSelect id="voice-party" parties={parties} partyError={partyError} value={partyId} disabled={busy} onChange={setPartyId} />
      <label htmlFor="voice-file" className="text-sm font-medium">
        Voice note file (.opus or .ogg from WhatsApp; also .m4a, .mp3, .wav, .webm; at most 16 MB)
      </label>
      <input
        id="voice-file"
        ref={input}
        type="file"
        accept={AUDIO_ACCEPT}
        disabled={busy}
        className="text-base file:mr-3 file:rounded-md file:border file:bg-background file:px-3 file:py-1.5"
        onChange={(e) => setFile(e.target.files?.[0] ?? null)}
      />
      {file && (
        <p className="flex items-center gap-2 text-sm">
          <FileAudio className="size-4 shrink-0" /> {file.name} · {fileSize(file.size)}
        </p>
      )}
      {problem && <p className="text-sm text-red-700">{problem}</p>}

      {askNew && pending && <CheckFirst why={pending.why} onRestore={restore} onSendNew={() => submit(true)} />}

      <div className="flex flex-wrap gap-2">
        <Button size="lg" disabled={!ready} onClick={() => submit(false)}>
          {busy ? <Loader2 className="animate-spin" /> : retrySame ? <RotateCcw /> : <Upload />}
          {busy ? "Processing..." : retrySame ? "Retry the same voice note" : "Transcribe and process"}
        </Button>
      </div>
      {!enabled && <p className="text-sm text-muted-foreground">Not available in the server&apos;s current mode.</p>}
      {pending && (
        <p className="text-sm text-muted-foreground">
          The earlier voice note&apos;s retry details (file, sender and id) are kept only on this page: refreshing or closing it
          loses them. Agent activity links here open in a new tab.
        </p>
      )}

      {shown && <OutcomeNote shown={shown} busy={busy} pending={!!pending} />}
      {heard !== null && (
        <div className="rounded-md border px-3 py-2">
          <p className="text-sm font-medium">What was heard (check it, especially numbers):</p>
          <p className="whitespace-pre-wrap text-base">{heard}</p>
          <p className="mt-1 text-xs text-muted-foreground">Imported voice note · transcribed by Groq · not verified by WhatsApp</p>
        </div>
      )}
    </>
  );
}
