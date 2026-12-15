"use client";
import { useEffect, useRef, useState } from "react";
import { hostedClient as client } from "@/lib/hosted/runtime";
import type { Job } from "@/lib/hosted/types";
import type { Party } from "@/lib/types";
import { errorText, scoped } from "./shared";

const AUDIO: Record<string, string> = { ogg: "audio/ogg", opus: "audio/opus", mp3: "audio/mpeg", m4a: "audio/mp4", wav: "audio/wav", webm: "audio/webm" };

const IMPORT_SLOT = (userId: string, workspaceId: string) =>
  `udyog:hosted-import:v1:${encodeURIComponent(userId)}:${encodeURIComponent(workspaceId)}`;

export function ImportMessage({ userId, workspaceId, voiceEnabled, onDone }: { userId: string; workspaceId: string; voiceEnabled: boolean; onDone: () => void }) {
  const [parties, setParties] = useState<Party[]>([]);
  const [partyId, setPartyId] = useState("");
  const [text, setText] = useState("");
  const [channel, setChannel] = useState<"manual_text" | "manual_voice">("manual_text");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [pending, setPending] = useState<{ partyId: string; text: string; channel: "manual_text" | "manual_voice"; key: string } | null>(null);
  const [job, setJob] = useState<Job | null>(null);

  const restored = useRef(false);
  useEffect(() => {
    if (restored.current) return;
    restored.current = true;
    const timer = setTimeout(() => {
    try {
      const raw = window.sessionStorage.getItem(IMPORT_SLOT(userId, workspaceId));
      if (raw) {
        const saved = JSON.parse(raw) as { key?: string; partyId?: string; channel?: "manual_text" | "manual_voice" };
        if (saved.key && /^[A-Za-z0-9_-]{8,64}$/.test(saved.key)) {
          setPending({ partyId: saved.partyId ?? "", text: "", channel: saved.channel === "manual_voice" ? "manual_voice" : "manual_text", key: saved.key });
          if (saved.partyId) setPartyId(saved.partyId);
          setError("A previous import may have been admitted. Re-enter its exact original text, then retry — the same submission key is kept. Nothing was resubmitted automatically.");
        }
      }
    } catch { /* storage unavailable: import proceeds without reload recovery */ }
    }, 0);
    const epoch = client.epoch;
    void scoped<Party[]>("GET", "/parties")
      .then((rows) => { if (client.isCurrent(epoch)) setParties(rows.filter((p) => p.type !== "owner")); })
      .catch((e) => { if (client.isCurrent(epoch)) setError(errorText(e)); });
    return () => clearTimeout(timer);
  }, [userId, workspaceId]);

  const transcribe = async (file: File) => {
    if (file.size > 16 * 1024 * 1024) { setError("Voice note must be under 16 MB."); return; }
    const mime = file.type || AUDIO[file.name.split(".").pop()?.toLowerCase() ?? ""];
    if (!mime || ![...Object.values(AUDIO), "audio/opus", "audio/x-m4a", "audio/x-wav"].includes(mime)) {
      setError("Choose an OGG, MP3, M4A, WAV or WebM voice note."); return;
    }
    setBusy(true); setError("");
    const epoch = client.epoch;
    try {
      const result = await client.request<{ transcript: string }>("POST", "/hosted/voice/transcribe",
        new Blob([file], { type: mime }), { workspace: true, timeoutMs: 75000 });
      if (client.isCurrent(epoch)) { setText(result.transcript); setChannel("manual_voice"); }
    } catch (e) { if (client.isCurrent(epoch)) setError(errorText(e)); }
    finally { if (client.isCurrent(epoch)) setBusy(false); }
  };

  const submit = async () => {
    const trimmed = text.trim();
    if (!partyId || !trimmed || busy || job) return;
    if (pending && pending.text && (pending.partyId !== partyId || pending.text !== trimmed || pending.channel !== channel)) {
      setError("An earlier import may have been admitted. Restore the same sender and text before retrying."); return;
    }
    const request = pending && pending.text ? pending : { ...pending, partyId, text: trimmed, channel, key: pending?.key ?? crypto.randomUUID() };
    setPending(request); setBusy(true); setError("");
    try { window.sessionStorage.setItem(IMPORT_SLOT(userId, workspaceId), JSON.stringify({ key: request.key, partyId, channel })); } catch { /* see restore note */ }
    try {
      const result = await scoped<Job>("POST", "/hosted/agent/import", {
        party_id: request.partyId, text: request.text, channel: request.channel, idempotency_key: request.key,
      });
      setJob(result); onDone();
    } catch (e) { setError(`${errorText(e)} Retry with the same sender and text; check Agent activity first if the outcome is unclear.`); }
    finally { setBusy(false); }
  };

  const refresh = async () => {
    if (!job) return;
    try { const latest = await scoped<Job>("GET", `/hosted/agent/jobs/${encodeURIComponent(job.job_id)}`); setJob(latest); if (latest.result_run_id) onDone(); }
    catch (e) { setError(errorText(e)); }
  };

  return <section className="h-card space-y-3 p-4" aria-label="Import a WhatsApp message">
    <h2 className="text-lg font-bold">Import a WhatsApp message</h2>
    <p className="h-help">Choose the sender and paste their message or upload their saved voice note. Review the text before processing. The agent treats it as the sender&apos;s unverified words; outbound messages still require approval.</p>
    <label className="h-label" htmlFor="import-sender">Sender</label>
    <select id="import-sender" className="h-input" value={partyId} onChange={(e) => setPartyId(e.target.value)} disabled={busy || Boolean(job)}>
      <option value="">Choose a contact</option>
      {parties.map((p) => <option key={p.id} value={p.id}>{p.name} ({p.type})</option>)}
    </select>
    <p className="h-help mt-1">Add or manage WhatsApp contacts from the Contacts page.</p>
    {voiceEnabled && <label className="h-help block">Saved voice note
      <input className="h-input mt-1" type="file" accept=".ogg,.opus,.mp3,.m4a,.wav,.webm,audio/*" disabled={busy || Boolean(job)} onChange={(e) => {
        const file = e.target.files?.[0]; e.target.value = ""; if (file) void transcribe(file);
      }} />
    </label>}
    <label className="h-label" htmlFor="import-text">{channel === "manual_voice" ? "Transcript to review" : "Message exactly as received"}</label>
    <textarea id="import-text" className="h-input min-h-28" maxLength={4096} value={text} onChange={(e) => setText(e.target.value)} disabled={busy || Boolean(job)} />
    {channel === "manual_voice" && <p className="h-help">Spoken message. Check quantities and prices; a voice quote is not treated as a firm written rate.</p>}
    <div className="flex flex-wrap gap-2">
      <button className="h-btn h-btn-primary" type="button" disabled={!partyId || !text.trim() || busy || Boolean(job)} onClick={() => void submit()}>{busy ? "Processing…" : pending ? "Retry same import" : "Process reviewed message"}</button>
      {job && <button className="h-btn h-btn-secondary" type="button" onClick={() => void refresh()}>Check status</button>}
      {job && <button className="h-btn h-btn-secondary" type="button" onClick={() => { setJob(null); setPending(null); setText(""); setChannel("manual_text"); setError(""); try { window.sessionStorage.removeItem(IMPORT_SLOT(userId, workspaceId)); } catch { /* noop */ } }}>New import</button>}
    </div>
    {job && <p role="status" className="h-help">Import {job.state}. {job.result_run_id ? "Its agent run is in the activity list." : "Check status to see the result."}</p>}
    {error && <p role="alert" className="h-alert">{error}</p>}
  </section>;
}
