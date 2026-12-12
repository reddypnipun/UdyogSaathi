// Assisted WhatsApp (manual outbound mode), the dashboard's decisions in plain functions. No network, no React:
// screens pass in the calls. Type-only imports, so `node --test` (npm test) runs this file as it is.
// Rules (docs/CONTRACTS.md, manual outbound mode):
// - The mode comes from GET /capabilities only, never from a failed /simulate call. Unknown = nothing mode-dependent.
// - A submission keeps ONE request_id with its exact text and sender; only that same payload is ever retried.
// - Approve, then ask for the link; never approve again because the link or the browser failed.
// - Only a backend URL that is exactly https://wa.me/<digits>?text=... is ever opened. Nothing here sends anything.
import type { ApprovalRequest, Capabilities, DecideOut, RunStatus, SubmitOut, WhatsAppLinkOut } from "./types";

// ---------------------------------------------------------------- mode
export type ModeView = {
  label: "Assisted WhatsApp" | "Simulated WhatsApp" | "Cloud WhatsApp" | "Configuration error" | "Mode unknown";
  detail: string;
  tone: "ok" | "info" | "warn" | "bad";
};

/** caps = null when GET /capabilities failed or has not answered yet. */
export function modeView(caps: Capabilities | null): ModeView {
  if (!caps) return { label: "Mode unknown", detail: "Could not read the server's mode: mode-dependent actions are off.", tone: "bad" };
  if (caps.outbound_mode === "manual")
    return { label: "Assisted WhatsApp", detail: "The app sends nothing: you send approved messages from your own WhatsApp.", tone: "ok" };
  if (caps.outbound_mode === "invalid")
    return { label: "Configuration error", detail: "WHATSAPP_OUTBOUND_MODE is not valid on the server: nothing can be sent or approved.", tone: "bad" };
  if (caps.dry_run) return { label: "Simulated WhatsApp", detail: "Dry run: nothing really goes out on WhatsApp.", tone: "info" };
  return { label: "Cloud WhatsApp", detail: "Approved messages are sent through the WhatsApp Cloud API.", tone: "warn" };
}

export const isManualMode = (caps: Capabilities | null) => caps?.outbound_mode === "manual";

/** decide's `sent` for manual mode: {manual: true, delivery_status: "awaiting_manual_send"}. */
export const isManualSent = (sent: DecideOut["sent"] | undefined) =>
  sent != null &&
  (sent as { manual?: unknown }).manual === true &&
  (sent as { delivery_status?: unknown }).delivery_status === "awaiting_manual_send";

// ---------------------------------------------------------------- the WhatsApp link
/** The backend URL if it is exactly a Click-to-Chat link (https, host wa.me, no credentials or port, path = digits,
 *  only a text parameter); else null. The URL is used as given: never rebuilt from anything in the browser. */
export function safeWhatsAppUrl(raw: unknown): string | null {
  if (typeof raw !== "string") return null;
  let u: URL;
  try {
    u = new URL(raw);
  } catch {
    return null;
  }
  if (u.protocol !== "https:" || u.hostname !== "wa.me" || u.port !== "" || u.username !== "" || u.password !== "") return null;
  if (!/^\/[0-9]{8,15}$/.test(u.pathname) || u.hash !== "") return null;
  const keys = [...u.searchParams.keys()];
  if (keys.length !== 1 || keys[0] !== "text") return null;
  return u.href === raw ? raw : null; // already canonical: what is opened is exactly what was checked
}

/** The minimal window surface used to open a link (a real Window, or a fake in tests). */
export interface LinkWindow {
  location: { replace(url: string): void };
  close(): void;
  closed?: boolean;
}

/** Send a tab opened at click time (before any await, so popup blockers allow it) to the link. Returns whether it was
 *  navigated; it never proves WhatsApp opened, so the screen always keeps an "Open WhatsApp" button too. */
export function sendTabTo(tab: LinkWindow | null, url: string | null): boolean {
  if (!tab || tab.closed) return false;
  if (!url) {
    tab.close(); // nothing safe to show: never leave an empty tab behind
    return false;
  }
  try {
    tab.location.replace(url);
    return true;
  } catch {
    return false;
  }
}

// Mock data never has a real link (a made-up number may belong to someone): the mock link route answers this, which
// safeWhatsAppUrl refuses, and on mocks no tab is ever opened.
export const MOCK_WHATSAPP_URL = "mock:whatsapp-not-opened";

// ---------------------------------------------------------------- approve, then the link
export type ApproveOutcome =
  | { kind: "decide_failed"; error: unknown } // nothing approved by this click (the stored state tells the rest)
  | { kind: "not_manual"; res: DecideOut } // approved, but the server did not answer in manual mode: no link asked
  | { kind: "link_failed"; error: unknown } // approved and awaiting manual send; the link was refused or failed
  | { kind: "bad_link"; link: WhatsAppLinkOut } // approved; the server's URL is not a Click-to-Chat link: not opened
  | { kind: "mock"; link: WhatsAppLinkOut } // mock data: approved, nothing opened
  | { kind: "link_ready"; url: string; link: WhatsAppLinkOut }; // the fresh URL, for THIS opening attempt only

/** One click: decide, then (only for a manual approval) the link. Each call runs at most once; never retried. The
 *  URL returned is used at once by the caller and never kept: any later opening asks openFreshLink. */
export async function approveThenLink(calls: {
  decide: () => Promise<DecideOut>;
  link: () => Promise<WhatsAppLinkOut>;
  mock?: boolean;
}): Promise<ApproveOutcome> {
  let res: DecideOut;
  try {
    res = await calls.decide();
  } catch (error) {
    return { kind: "decide_failed", error };
  }
  if (res.status !== "approved" || !isManualSent(res.sent)) return { kind: "not_manual", res };
  let link: WhatsAppLinkOut;
  try {
    link = await calls.link();
  } catch (error) {
    return { kind: "link_failed", error };
  }
  if (calls.mock) return { kind: "mock", link };
  const url = safeWhatsAppUrl(link.url);
  return url ? { kind: "link_ready", url, link } : { kind: "bad_link", link };
}

/** What a manual approval allows now, from its STORED record (the backend's eligibility, re-read after any error). */
export function manualActions(a: ApprovalRequest | null): { canOpen: boolean; canConfirm: boolean } {
  const waiting = a?.status === "approved" && a.delivery_status === "awaiting_manual_send";
  return { canOpen: waiting, canConfirm: waiting };
}

/** Whether the dashboard offers "Open WhatsApp" for this record: manual mode known AND the record still waits. */
export const reopenAllowed = (caps: Capabilities | null, stored: ApprovalRequest | null | undefined) =>
  isManualMode(caps) && manualActions(stored ?? null).canOpen;

export type OpenResult =
  | { kind: "opened"; navigated: boolean; masked: string } // a FRESH checked link went to the tab opened at click time
  | { kind: "mock"; masked: string } // mock data: nothing was opened
  | { kind: "problem"; text: string }; // no link: the tab (if any) was closed

/** Every "Open WhatsApp" after the approval itself (reopen, popup fallback): the tab is opened synchronously (before
 *  the first await, so it still counts as the click), then a FRESH link is asked for; the server re-checks the
 *  message every time. There is no URL parameter: an earlier link can never be reused. Never decides anything. */
export async function openFreshLink(deps: {
  mock: boolean;
  openTab: () => LinkWindow | null;
  link: () => Promise<WhatsAppLinkOut>;
  reread: () => Promise<ApprovalRequest | null>;
  errorOf: (e: unknown) => { status: number; detail: string };
}): Promise<OpenResult> {
  const tab = deps.mock ? null : deps.openTab();
  let link: WhatsAppLinkOut;
  try {
    link = await deps.link();
  } catch (e) {
    tab?.close();
    const { status, detail } = deps.errorOf(e);
    return { kind: "problem", text: manualProblem(status, detail, await deps.reread()) };
  }
  if (deps.mock) return { kind: "mock", masked: link.recipient.phone_masked };
  const url = safeWhatsAppUrl(link.url);
  if (!url) {
    tab?.close();
    return { kind: "problem", text: "The server's answer was not a WhatsApp Click-to-Chat link, so nothing was opened." };
  }
  return { kind: "opened", navigated: sendTabTo(tab, url), masked: link.recipient.phone_masked };
}

/** Words for a failed link or "I've sent it" request. Never decided by the status code alone: the stored record
 *  (read again after the error) says whether it was refused for good, already confirmed, or still waiting. */
export function manualProblem(status: number, detail: string, stored: ApprovalRequest | null): string {
  const d = detail.trim();
  if (stored?.delivery_status === "refused" && stored.status === "approved")
    return `Blocked by a safety check: no WhatsApp link will be given for this message. ${d} Draft it again.`;
  if (stored?.delivery_status === "owner_confirmed_sent")
    return "You already marked this message as sent; no new WhatsApp link is given.";
  if (stored && stored.status !== "approved") return `This message is ${stored.status}: nothing can be sent. ${d}`;
  if (status === 0 || status === -1) {
    // The request may or may not have reached the server: never claim that nothing changed.
    if (!stored)
      return `The outcome is unknown: ${d} The approval's current state could not be read either. Reload Approvals and check this approval's state before trying again.`;
    return `The connection failed or timed out, so the outcome of this click is unknown: ${d} The approval still reads as waiting for manual send; check it before trying again.`;
  }
  if (status === 503) return `The server cannot make WhatsApp links right now (service or configuration problem): ${d}`;
  if (status === 422) return `No WhatsApp link was made: ${d}`; // e.g. no registered contact; the record still waits
  if (status === 409) return `Not possible now: ${d}`; // e.g. approved before a server restart; see the detail
  return d || `Request failed (HTTP ${status}).`;
}

// ---------------------------------------------------------------- imports and instructions
export type RunOutcome = "processed" | "waiting_approval" | "blocked" | "failed" | "unknown";

export function runOutcome(status: RunStatus | string): RunOutcome {
  if (status === "done") return "processed";
  if (status === "waiting_approval") return "waiting_approval";
  if (status === "blocked") return "blocked";
  if (status === "error" || status === "budget_exceeded") return "failed";
  return "unknown"; // running or anything new: not success
}

export const RUN_WORDS: Record<RunOutcome, string> = {
  processed: "The agent finished.",
  waiting_approval: "The agent finished and something waits for your approval.",
  blocked: "The agent was blocked by a safety check; see Agent activity.",
  failed: "The agent ran into an error: the message was received but not fully processed. See Agent activity.",
  unknown: "The agent's outcome is not known yet; see Agent activity.",
};

export interface Payload {
  party_id?: string; // imports only; an instruction never names anyone
  text: string; // exactly as typed or pasted
  request_id: string;
}

/** The last submission whose outcome needs care before anything new is sent:
 *  ambiguous   = maybe processed (no answer, or still in progress): retry ONLY with the same payload and id;
 *  not_started = certainly not processed (503): the same payload may be retried;
 *  failed      = processing failed, or the run ended in error / budget_exceeded / an unknown state, and may have
 *                had effects: never retried under its id; a new submission needs
 *                the owner's explicit choice after checking Agent activity. */
export interface Retryable<P = Payload> {
  payload: P;
  why: "ambiguous" | "not_started" | "failed";
}

export type SubmitOutcome =
  | { kind: "done"; out: SubmitOut; run: RunOutcome }
  | { kind: "ambiguous"; message: string } // network failure or timeout: it may have been processed
  | { kind: "not_started"; message: string } // 503: nothing stored or claimed; the same request can be retried
  | { kind: "in_progress"; message: string } // 409: the same request is still being processed
  | { kind: "processing_failed"; message: string } // 500 / 409 failed: may have had effects; never resent
  | { kind: "id_conflict"; message: string } // 409: this request_id was used for something else
  | { kind: "invalid"; message: string } // 422, or an unknown sender (404 with a reason)
  | { kind: "off"; message: string }; // 404: the route is not open in this mode

/** Classify a submission's answer. status 0 = unreachable, -1 = timed out (see api.ts). 409 and 404 are told apart
 *  by the API's detail, not by the code alone. */
export function classifySubmit(
  result: { ok: true; out: SubmitOut } | { ok: false; status: number; detail: string },
  opts: { audio?: boolean } = {}
): SubmitOutcome {
  if (result.ok) return { kind: "done", out: result.out, run: runOutcome(result.out.status) };
  const { status, detail } = result;
  if (opts.audio) {
    // POST /assisted/import-audio: a failed transcription stored nothing and released its id (502); a file the
    // server will not take (413 too large, 415 not a supported audio file) was refused before anything happened.
    if (status === 502)
      return { kind: "not_started", message: `Not processed: ${detail} You can retry the same voice note.` };
    if (status === 413 || status === 415) return { kind: "invalid", message: detail };
  }
  if (status === 0 || status === -1)
    return {
      kind: "ambiguous",
      message: `${status === -1 ? "No answer in time" : "The connection failed"}: the server may still have processed it. Retry sends the same message with the same request id, so it is not processed twice while the server keeps running.`,
    };
  if (status === 503) return { kind: "not_started", message: `Not processed: ${detail} You can retry the same message.` };
  if (status === 409) {
    // "still being processed" (text), "still being worked on" (instruction), "still being transcribed" (voice note)
    if (/still being (processed|worked on|transcribed)/i.test(detail)) return { kind: "in_progress", message: detail };
    if (/already used for a different/i.test(detail)) return { kind: "id_conflict", message: detail };
    return { kind: "processing_failed", message: detail };
  }
  if (status === 500) return { kind: "processing_failed", message: detail };
  if (status === 404 && !/unknown party/i.test(detail))
    return { kind: "off", message: "This is not available in the server's current mode. Nothing was sent." };
  if (status === 404 || status === 422) return { kind: "invalid", message: detail };
  return { kind: "processing_failed", message: `Unexpected answer (HTTP ${status}): ${detail}` };
}

/** What a submission leaves behind (with its exact payload), or null when it finished or was refused outright. */
export function retryableAfter<P>(outcome: SubmitOutcome, payload: P): Retryable<P> | null {
  if (outcome.kind === "ambiguous" || outcome.kind === "in_progress") return { payload, why: "ambiguous" };
  if (outcome.kind === "not_started") return { payload, why: "not_started" };
  if (outcome.kind === "processing_failed") return { payload, why: "failed" };
  // Received, but the run failed (error, budget_exceeded) or its outcome is not known: the message is already stored
  // and may have had effects, so a new submission needs the same care as a failed one (never a quick fresh id).
  if (outcome.kind === "done" && (outcome.run === "failed" || outcome.run === "unknown")) return { payload, why: "failed" };
  return null;
}

export const samePayloadContent = (p: Payload, form: { party_id?: string; text: string }) =>
  (p.party_id ?? "") === (form.party_id ?? "") && p.text === form.text;

/** The next submission. An ambiguous or not-started one whose content still matches the form is retried as it was
 *  (same payload, same id). A NEW id is used only when nothing needs care, or when the owner explicitly chose to send
 *  a new one after an ambiguous or failed outcome (they were told to check Agent activity first). */
export function nextSubmission(
  pending: Retryable | null,
  form: { party_id?: string; text: string },
  newId: () => string,
  confirmedNew = false
): { payload: Payload; reused: boolean } | { needsConfirm: true } {
  if (pending && pending.why !== "failed" && samePayloadContent(pending.payload, form))
    return { payload: pending.payload, reused: true };
  if (pending && pending.why !== "not_started" && !confirmedNew) return { needsConfirm: true };
  const payload: Payload = { text: form.text, request_id: newId() };
  if (form.party_id !== undefined) payload.party_id = form.party_id;
  return { payload, reused: false };
}

// ---------------------------------------------------------------- voice-note imports (batch 4)
// The same list as the API's (api/assisted.py AUDIO_FORMATS; .opus is an Ogg file). The browser checks the name and
// size only to help; the server decides from the file's content.
export const AUDIO_EXTENSIONS = [".opus", ".ogg", ".m4a", ".mp3", ".wav", ".webm"] as const;
export const AUDIO_ACCEPT = AUDIO_EXTENSIONS.join(",");
export const AUDIO_MAX_BYTES = 16 * 1024 * 1024; // the API's bound (WhatsApp's own audio limit)

export function fileSize(bytes: number): string {
  if (bytes < 1024) return `${bytes} bytes`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

/** Why this file cannot be sent, or null. A hint only: the API checks the content itself. */
export function audioFileProblem(file: { name: string; size: number }): string | null {
  const name = file.name.toLowerCase();
  if (!AUDIO_EXTENSIONS.some((ext) => name.endsWith(ext)))
    return `Not a supported voice note. Use a file saved from WhatsApp (.opus or .ogg), or ${AUDIO_EXTENSIONS.slice(2).join(", ")} audio.`;
  if (file.size === 0) return "The file is empty.";
  if (file.size > AUDIO_MAX_BYTES) return `The file is ${fileSize(file.size)}; the limit is ${fileSize(AUDIO_MAX_BYTES)}.`;
  return null;
}

/** One voice-note submission: the exact File object (kept in memory only), its sender and its request id. */
export interface AudioPayload<F = unknown> {
  party_id: string;
  file: F;
  request_id: string;
}

/** As nextSubmission, for voice notes: "the same" means the same sender AND the very same File object (never only
 *  its name), so a retry re-sends exactly what was sent under that request id. */
export function nextAudioSubmission<F>(
  pending: Retryable<AudioPayload<F>> | null,
  form: { party_id: string; file: F },
  newId: () => string,
  confirmedNew = false
): { payload: AudioPayload<F>; reused: boolean } | { needsConfirm: true } {
  const same = pending !== null && pending.payload.party_id === form.party_id && pending.payload.file === form.file;
  if (pending && pending.why !== "failed" && same) return { payload: pending.payload, reused: true };
  if (pending && pending.why !== "not_started" && !confirmedNew) return { needsConfirm: true };
  return { payload: { party_id: form.party_id, file: form.file, request_id: newId() }, reused: false };
}
