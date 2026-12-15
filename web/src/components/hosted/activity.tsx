"use client";
import { useCallback, useEffect, useRef, useState } from "react";
import {
  AlertTriangle,
  Ban,
  CheckCircle2,
  ChevronDown,
  Clock,
  Loader2,
  Mic,
  RefreshCw,
  RotateCcw,
  XCircle,
} from "lucide-react";
import { RUN_STATUS, stepMeta } from "@/components/activity/step-meta";
import { ApiError } from "@/lib/api-error";
import { dateTimeOf, timeOf } from "@/lib/format";
import { EXAMPLE_PROMPTS, JOB_STATE_VIEW, isTerminalJob, type StatusTone } from "@/lib/hosted/command-centre";
import { decideSubmission, isConflictStatus, payloadDigest } from "@/lib/hosted/submission";
import { clearRecovery, readRecovery, saveRecovery } from "@/lib/hosted/recovery";
import { hostedClient as client } from "@/lib/hosted/runtime";
import type { Job, JobState } from "@/lib/hosted/types";
import type { AgentRun, AgentStep } from "@/lib/types";
import { cn } from "@/lib/utils";
import { AgentComposer } from "./composer";
import { ImportMessage } from "./import-message";
import { errorText, scoped } from "./shared";

const TONE_BADGE: Record<StatusTone, string> = {
  neutral: "h-badge-neutral",
  info: "h-badge-info",
  good: "h-badge-good",
  warn: "h-badge-warn",
  bad: "h-badge-bad",
};

const RUN_TONE: Record<AgentRun["status"], string> = {
  running: "h-badge-info",
  done: "h-badge-good",
  waiting_approval: "h-badge-warn",
  blocked: "h-badge-bad",
  error: "h-badge-bad",
  budget_exceeded: "h-badge-bad",
};

function JobStateIcon({ state }: { state: JobState }) {
  if (state === "queued") return <Clock aria-hidden />;
  if (state === "running") return <Loader2 className="animate-spin" aria-hidden />;
  if (state === "succeeded") return <CheckCircle2 aria-hidden />;
  if (state === "failed") return <XCircle aria-hidden />;
  if (state === "cancelled") return <Ban aria-hidden />;
  return <AlertTriangle aria-hidden />;
}

export function Activity({ userId, workspaceId, voiceEnabled = false, canImport = false, isOwner = false }: { userId: string; workspaceId: string; voiceEnabled?: boolean; canImport?: boolean; isOwner?: boolean }) {
  const [text, setText] = useState("");
  const [submission, setSubmission] = useState<{ text: string | null; key: string; digest: string | null } | null>(null);
  const [job, setJob] = useState<Job | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [voiceBusy, setVoiceBusy] = useState(false);
  const [voiceNote, setVoiceNote] = useState("");
  const [runs, setRuns] = useState<AgentRun[]>([]);
  const [steps, setSteps] = useState<AgentStep[]>([]);
  const [selectedRun, setSelectedRun] = useState<string | null>(null);
  const [traceBusy, setTraceBusy] = useState(false);
  const composerRef = useRef<HTMLTextAreaElement>(null);

  useEffect(() => {
    const timer = setTimeout(() => {
      try {
        const saved = readRecovery(window.sessionStorage, userId, workspaceId);
        if (!saved) return;
        setSubmission({ text: null, key: saved.key, digest: saved.digest ?? null });
        if (saved.jobId) {
          void scoped<Job>("GET", `/hosted/agent/jobs/${encodeURIComponent(saved.jobId)}`)
            .then(setJob)
            .catch((e) =>
              setError(`Could not restore job status: ${errorText(e)}. No job was resubmitted.`)
            );
        } else {
          setError(
            saved.digest
              ? "A previous submission may have been admitted. Re-enter its exact original instruction to retry safely with the preserved key — if the text changed, start a new instruction instead. Nothing was resubmitted automatically."
              : "A previous submission may have been admitted, but its original text is not recorded here. Check Activity History before retrying; use Start a new instruction for a changed message. Nothing was resubmitted automatically."
          );
        }
      } catch (e) {
        setError(errorText(e));
      }
    }, 0);
    return () => clearTimeout(timer);
  }, [userId, workspaceId]);

  const refreshRuns = useCallback(async () => {
    const epoch = client.epoch;
    const value = await scoped<AgentRun[]>("GET", "/runs");
    if (client.isCurrent(epoch)) setRuns(value);
  }, []);

  useEffect(() => {
    const timer = setTimeout(() => {
      void refreshRuns().catch((e) => setError(errorText(e)));
    }, 0);
    return () => clearTimeout(timer);
  }, [refreshRuns]);

  const openRun = useCallback(async (id: string) => {
    setSelectedRun(id);
    setSteps([]);
    setTraceBusy(true);
    setError("");
    const epoch = client.epoch;
    try {
      const [runList, stepList] = await Promise.all([
        scoped<AgentRun[]>("GET", "/runs"),
        scoped<AgentStep[]>("GET", `/runs/${encodeURIComponent(id)}/steps`),
      ]);
      if (client.isCurrent(epoch)) {
        setRuns(runList);
        setSteps(stepList);
      }
    } catch (e) {
      if (client.isCurrent(epoch)) setError(`Could not load run ${id}: ${errorText(e)}`);
    } finally {
      if (client.isCurrent(epoch)) setTraceBusy(false);
    }
  }, []);

  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!text.trim() || busy || voiceBusy) return;
    // Same bound-key rule as the import panel: the key may only be reused for the EXACT original instruction
    // (digest over workspace + text). A changed text is never sent under the old key (server would 409).
    const digest = payloadDigest([workspaceId, text.trim()]);
    const decision = decideSubmission(
      submission ? { key: submission.key, digest: submission.digest } : null,
      digest,
      () => crypto.randomUUID()
    );
    if (decision.action === "conflict") {
      setError(
        "This instruction differs from the earlier submission, which may already have been admitted. Check Activity History, then use Start a new instruction to send the changed text with a fresh key."
      );
      return;
    }
    if (decision.action === "uncertain") {
      setError(
        "An earlier submission may have been admitted, but its original text is not recorded here, so this cannot be proven identical. Check Activity History first; use Start a new instruction to send as a new request."
      );
      return;
    }
    const intended = { text: text.trim(), key: decision.key, digest: decision.digest };
    try {
      saveRecovery(window.sessionStorage, userId, workspaceId, { key: intended.key, jobId: null, digest: intended.digest });
    } catch {
      setError("Session storage is unavailable. Submission is paused because its retry key could be lost on reload.");
      return;
    }
    setSubmission(intended);
    setBusy(true);
    setError("");
    try {
      const admitted = await scoped<Job>("POST", "/hosted/agent/jobs", {
        text: text.trim(),
        idempotency_key: intended.key,
      });
      setJob(admitted);
      try {
        saveRecovery(window.sessionStorage, userId, workspaceId, {
          key: intended.key,
          jobId: admitted.job_id,
          digest: intended.digest,
        });
      } catch {
        setError(
          "Job admitted, but its ID could not be saved for reload recovery. Keep this page open and note the job ID."
        );
      }
    } catch (err) {
      if (err instanceof ApiError && isConflictStatus(err)) {
        setSubmission(intended);
        setError(
          `${errorText(err)} This submission key is already bound to the earlier request. Check Activity History, then use Start a new instruction to send with a fresh key.`
        );
      } else {
        setError(
          `${errorText(err)} Retry with the same instruction keeps the same submission key. Check job status if an ID was returned.`
        );
      }
    } finally {
      setBusy(false);
    }
  };

  const jobId = job?.job_id;
  const jobState = job?.state;
  useEffect(() => {
    if (!jobId || !jobState || isTerminalJob(jobState)) return;
    let alive = true;
    let attempts = 0;
    const epoch = client.epoch;
    const tick = async () => {
      if (!alive || attempts++ >= 60) {
        if (alive) setError("Automatic status checks stopped. Use Check status; no new job was created.");
        return;
      }
      try {
        const latest = await scoped<Job>("GET", `/hosted/agent/jobs/${encodeURIComponent(jobId)}`);
        if (alive && client.isCurrent(epoch)) {
          setJob(latest);
          setError("");
          if (isTerminalJob(latest.state)) return;
        }
      } catch (err) {
        if (alive && client.isCurrent(epoch)) {
          setError(`Status unavailable: ${errorText(err)}. No new job was created.`);
        }
      }
      if (alive) timer = setTimeout(tick, 3000);
    };
    let timer = setTimeout(tick, 3000);
    return () => {
      alive = false;
      clearTimeout(timer);
    };
  }, [jobId, jobState]);

  // Once a job finishes and points at a stored result run, load that run's real final text and steps.
  const resultRunId = job?.result_run_id ?? null;
  useEffect(() => {
    if (!resultRunId) return;
    const timer = setTimeout(() => {
      void openRun(resultRunId);
    }, 0);
    return () => clearTimeout(timer);
  }, [resultRunId, openRun]);

  const cancel = async () => {
    if (!job) return;
    try {
      setJob(await scoped<Job>("POST", `/hosted/agent/jobs/${encodeURIComponent(job.job_id)}/cancel`));
    } catch (err) {
      setError(errorText(err));
    }
  };

  const check = async () => {
    if (!job) return;
    try {
      setJob(await scoped<Job>("GET", `/hosted/agent/jobs/${encodeURIComponent(job.job_id)}`));
      setError("");
    } catch (err) {
      setError(errorText(err));
    }
  };

  const startNew = () => {
    clearRecovery(window.sessionStorage, userId, workspaceId);
    setSubmission(null);
    setJob(null);
    setText("");
    setVoiceNote("");
    setError("");
    setSelectedRun(null);
    setSteps([]);
    composerRef.current?.focus();
  };

  // When a job finishes, refresh Activity History so its result is listed without a manual refresh.
  const jobTerminal = job !== null && isTerminalJob(job.state);
  useEffect(() => {
    if (!jobTerminal) return;
    const timer = setTimeout(() => { void refreshRuns().catch((e) => setError(errorText(e))); }, 0);
    return () => clearTimeout(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [jobTerminal, job?.job_id]);

  const applyPrompt = (prompt: string) => {
    setText(prompt);
    composerRef.current?.focus();
  };

  const transcribeVoice = async (file: File) => {
    if (file.size > 16 * 1024 * 1024) {
      setError("Voice note is too large. Choose an audio file under 16 MB.");
      return;
    }
    const extension = file.name.split(".").pop()?.toLowerCase() ?? "";
    const mimeByExtension: Record<string, string> = { ogg: "audio/ogg", opus: "audio/opus", mp3: "audio/mpeg", m4a: "audio/mp4", wav: "audio/wav", webm: "audio/webm" };
    const mime = file.type || mimeByExtension[extension];
    if (!mime || !["audio/ogg", "audio/opus", "audio/mpeg", "audio/mp3", "audio/mp4", "audio/m4a", "audio/x-m4a", "audio/wav", "audio/x-wav", "audio/webm"].includes(mime)) {
      setError("Choose an OGG, MP3, M4A, WAV or WebM voice note.");
      return;
    }
    const epoch = client.epoch;
    setVoiceBusy(true);
    setVoiceNote("");
    setError("");
    try {
      const result = await client.request<{ transcript: string; language: string }>("POST", "/hosted/voice/transcribe", new Blob([file], { type: mime }), { workspace: true, timeoutMs: 75000 });
      if (client.isCurrent(epoch)) {
        setText(result.transcript);
        setVoiceNote("Review the transcript, especially quantities and prices, before sending it to the agent.");
        composerRef.current?.focus();
      }
    } catch (e) {
      if (client.isCurrent(epoch)) setError(errorText(e));
    } finally {
      if (client.isCurrent(epoch)) setVoiceBusy(false);
    }
  };

  const promptDisabled = busy || Boolean(submission);
  const selected = selectedRun ? runs.find((run) => run.id === selectedRun) ?? null : null;
  const jobView = job ? JOB_STATE_VIEW[job.state] : null;

  return (
    <div className="space-y-6">
      <header className="space-y-1.5">
        <h1 className="h-title">AI Agent</h1>
        <p className="h-subtitle">
          Ask in plain language. The agent reads, uses tools for facts and numbers, and prepares outbound messages for
          your approval. Nothing is sent to an outside party from this box.
        </p>
      </header>

      {runs.length > 0 && runs[0].final_text && (
        <section className="h-card h-response-feature p-4 sm:p-5" aria-label="Latest AI response">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <h2 className="text-sm font-bold text-[var(--h-navy)]">Latest response</h2>
            <span className={cn("h-badge", RUN_TONE[runs[0].status])}>{RUN_STATUS[runs[0].status].label}</span>
          </div>
          <p className="mt-2 whitespace-pre-wrap break-words text-[0.94rem] leading-relaxed text-[var(--h-ink)]">{runs[0].final_text}</p>
          <button type="button" className="h-link mt-3 text-sm" onClick={() => void openRun(runs[0].id)}>
            View response and details
          </button>
        </section>
      )}

      <section aria-label="New agent instruction" className="space-y-2">
        <AgentComposer
          id="agent-instruction"
          inputRef={composerRef}
          value={text}
          onChange={setText}
          onSubmit={submit}
          busy={busy || voiceBusy}
          voiceAccessory={voiceEnabled ? (
            <label className="h-btn h-btn-secondary cursor-pointer">
              {voiceBusy ? <Loader2 className="size-4 animate-spin" aria-hidden /> : <Mic className="size-4" aria-hidden />}
              {voiceBusy ? "Transcribing" : "Voice note"}
              <input
                type="file"
                className="sr-only"
                accept=".ogg,.opus,.mp3,.m4a,.wav,.webm,audio/*"
                disabled={busy || voiceBusy || Boolean(submission)}
                onChange={(event) => {
                  const file = event.target.files?.[0];
                  event.target.value = "";
                  if (file) void transcribeVoice(file);
                }}
              />
            </label>
          ) : undefined}
          submitLabel={submission && !job ? "Retry same submission" : "Send to agent"}
          busyLabel="Submitting…"
          placeholder="e.g. Check the rate book for TMT 12mm and tell me what is missing…"
          hint="Status updates automatically. If interrupted, retrying uses the same submission so it does not run twice."
        />
        {voiceNote && <p role="status" className="h-help">{voiceNote}</p>}
        {submission && !job && (
          <div className="h-notice flex flex-wrap items-center gap-2">
            <p className="min-w-48 flex-1">
              Retry uses the preserved key only for the exact original instruction. Changed text is never sent under
              the old key — start a new instruction instead (a fresh key is generated on submit).
            </p>
            <button
              type="button"
              className="h-btn h-btn-outline h-btn-sm"
              onClick={() => {
                // Fresh start with a new key on next submit; the typed instruction is kept for editing.
                clearRecovery(window.sessionStorage, userId, workspaceId);
                setSubmission(null);
                setError("");
              }}
            >
              Start new instruction
            </button>
          </div>
        )}
      </section>

      {error && (
        <p role="alert" className="h-alert">
          {error}
        </p>
      )}

      {job && jobView && (
        <section className="h-card space-y-4 p-4 sm:p-5" aria-labelledby="current-job-title">
          <div className="flex flex-wrap items-start justify-between gap-3">
            <div>
              <p className="h-kicker">Current job</p>
              <h2 id="current-job-title" className="mt-1 text-lg font-bold text-[var(--h-navy)]">
                Job status
              </h2>
              <p className="h-help mt-1 max-w-2xl">{jobView.detail}</p>
            </div>
            <span className={cn("h-badge", TONE_BADGE[jobView.tone])}>
              <JobStateIcon state={job.state} /> {jobView.label}
            </span>
          </div>

          <div className="h-card-quiet p-3">
            <p className="h-kicker">Your instruction</p>
            {submission?.text ? (
              <p className="mt-1 whitespace-pre-wrap break-words text-sm leading-relaxed text-[var(--h-ink)]">
                {submission.text}
              </p>
            ) : (
              <p className="h-help mt-1">
                The instruction text is not stored in this browser after a reload. The server job record below is the
                stored state; nothing was resubmitted automatically.
              </p>
            )}
          </div>

          <dl className="grid grid-cols-2 gap-x-4 gap-y-2 text-sm sm:grid-cols-4">
            <div className="min-w-0">
              <dt className="h-kicker">Job ID</dt>
              <dd className="h-mono mt-0.5 overflow-wrap-anywhere text-xs">{job.job_id}</dd>
            </div>
            <div>
              <dt className="h-kicker">Attempts</dt>
              <dd className="h-tabular mt-0.5 font-semibold">{job.attempts}</dd>
            </div>
            <div>
              <dt className="h-kicker">Quota units used</dt>
              <dd className="h-tabular mt-0.5 font-semibold">{job.quota_used}</dd>
            </div>
            <div>
              <dt className="h-kicker">Created</dt>
              <dd className="mt-0.5 font-medium">{dateTimeOf(job.created_at)}</dd>
            </div>
          </dl>

          <div className="flex flex-wrap items-center gap-2">
            {job.cancel_requested && !isTerminalJob(job.state) && (
              <span className="h-badge h-badge-warn">
                <Clock aria-hidden /> Cancellation requested
              </span>
            )}
            {job.created === false && <span className="h-help">Existing job returned for this submission key.</span>}
          </div>

          {job.error && (
            <p role="alert" className="h-alert">
              <strong>Stored error:</strong> {job.error}
            </p>
          )}

          <div className="flex flex-wrap gap-2">
            <button type="button" className="h-btn h-btn-outline" onClick={check} disabled={jobState === "running" && false}>
              <RefreshCw className="size-4" aria-hidden /> Check status
            </button>
            {!isTerminalJob(job.state) && (
              <button type="button" className="h-btn h-btn-outline" onClick={cancel}>
                <Ban className="size-4" aria-hidden /> Cancel job
              </button>
            )}
            {job.result_run_id && (
              <button
                type="button"
                className="h-btn h-btn-primary"
                onClick={() => void openRun(job.result_run_id as string)}
                disabled={traceBusy && selectedRun === job.result_run_id}
              >
                {traceBusy && selectedRun === job.result_run_id ? (
                  <Loader2 className="size-4 animate-spin" aria-hidden />
                ) : (
                  <CheckCircle2 className="size-4" aria-hidden />
                )}
                View AI response
              </button>
            )}
            {isTerminalJob(job.state) && (
              <button type="button" className="h-btn h-btn-primary" onClick={startNew}>
                <RotateCcw className="size-4" aria-hidden /> Start a new instruction
              </button>
            )}
          </div>
        </section>
      )}

      {selectedRun && (
        <RunTracePanel
          runId={selectedRun}
          run={selected}
          steps={steps}
          busy={traceBusy}
          isResultRun={selectedRun === resultRunId}
        />
      )}

      {canImport && <ImportMessage userId={userId} workspaceId={workspaceId} voiceEnabled={voiceEnabled} onDone={() => void refreshRuns().catch((e) => setError(errorText(e)))} />}
      {isOwner && <OwnerOutbox />}

      <details className="h-card-quiet space-y-3 p-4">
        <summary className="flex cursor-pointer flex-wrap items-end justify-between gap-2">
          <span>
            <span className="h-kicker block">Things to ask</span>
            <span id="examples-title" className="mt-0.5 block text-lg font-bold text-[var(--h-navy)]">
              Practical requests — tap to open examples
            </span>
          </span>
          <span className="h-help max-w-xl">
            Using an example only fills the instruction box. Edit it before sending; nothing runs until you press Send
            to agent.
          </span>
        </summary>
        <div className="grid gap-3 md:grid-cols-2 xl:grid-cols-3">
          {EXAMPLE_PROMPTS.map((item) => (
            <article key={item.id} className="h-prompt-card">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <span className="h-badge h-badge-neutral">{item.workflow}</span>
                <span className="h-mono text-[0.64rem] uppercase tracking-[0.1em] text-[var(--h-ink-soft)]">
                  Example
                </span>
              </div>
              <h3 className="text-sm font-bold text-[var(--h-navy)]">{item.title}</h3>
              <p className="text-xs leading-relaxed text-[var(--h-ink-soft)]">{item.description}</p>
              <p className="h-mono line-clamp-3 rounded-lg border border-[var(--h-line)] bg-[var(--h-paper)] px-2.5 py-2 text-[0.68rem] leading-relaxed text-[#3f4a58]">
                {item.prompt}
              </p>
              <button
                type="button"
                className="h-btn h-btn-outline h-btn-sm mt-auto self-start"
                disabled={promptDisabled}
                onClick={() => applyPrompt(item.prompt)}
                aria-label={`Use example: ${item.title}`}
              >
                Use example
              </button>
            </article>
          ))}
        </div>
      </details>

      <section className="h-card space-y-3 p-4 sm:p-5" aria-labelledby="runs-title">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div>
            <p className="h-kicker">Stored work</p>
            <h2 id="runs-title" className="mt-0.5 text-lg font-bold text-[var(--h-navy)]">
              Activity History
            </h2>
            <p className="h-help mt-1">
              Requests this workspace has made. Open one to read its response and details.
            </p>
          </div>
          <button
            type="button"
            className="h-btn h-btn-outline h-btn-sm"
            onClick={() => void refreshRuns().catch((e) => setError(errorText(e)))}
          >
            <RefreshCw className="size-3.5" aria-hidden /> Refresh
          </button>
        </div>
        {runs.length === 0 ? (
          <p className="h-card-quiet p-4 text-sm text-[var(--h-ink-soft)]">No runs yet.</p>
        ) : (
          <ul className="space-y-2">
            {runs.map((run) => (
              <li key={run.id}>
                <button
                  type="button"
                  className={cn(
                    "h-card-quiet block w-full p-3 text-left transition-colors hover:bg-[var(--h-paper-muted)]",
                    selectedRun === run.id && "border-[var(--h-steel)] bg-[var(--h-steel-soft)]"
                  )}
                  aria-pressed={selectedRun === run.id}
                  onClick={() => void openRun(run.id)}
                >
                  <div className="flex flex-wrap items-center gap-2">
                    <span className={cn("h-badge", RUN_TONE[run.status])}>{RUN_STATUS[run.status].label}</span>
                    <span className="h-mono text-[0.68rem] text-[var(--h-ink-soft)]">{run.id}</span>
                    <span className="h-help ml-auto">{dateTimeOf(run.started_at)}</span>
                  </div>
                  <p className="mt-1.5 line-clamp-2 text-sm leading-relaxed text-[var(--h-ink)]">
                    {run.final_text ?? "No final message was stored for this run."}
                  </p>
                </button>
              </li>
            ))}
          </ul>
        )}
      </section>
    </div>
  );
}

function RunTracePanel({
  runId,
  run,
  steps,
  busy,
  isResultRun,
}: {
  runId: string;
  run: AgentRun | null;
  steps: AgentStep[];
  busy: boolean;
  isResultRun: boolean;
}) {
  const panelRef = useRef<HTMLElement>(null);
  useEffect(() => {
    panelRef.current?.scrollIntoView({ behavior: "smooth", block: "nearest" });
  }, [runId]);
  return (
    <section ref={panelRef} className="h-card h-rise space-y-4 p-4 sm:p-5" aria-labelledby="trace-title">
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div>
          <p className="h-kicker">{isResultRun ? "Latest request result" : "Activity history"}</p>
          <h2 id="trace-title" className="mt-0.5 text-lg font-bold text-[var(--h-navy)]">
            AI response
          </h2>
          <p className="h-mono mt-1 text-[0.68rem] text-[var(--h-ink-soft)]">Run {runId}</p>
        </div>
        {run && <span className={cn("h-badge", RUN_TONE[run.status])}>{RUN_STATUS[run.status].label}</span>}
      </div>

      {!run ? (
        <p className="h-card-quiet p-3 text-sm text-[var(--h-ink-soft)]">
          {busy ? "Loading the stored run…" : "This run is not in the latest run list. Refresh workspace runs and try again."}
        </p>
      ) : (
        <>
          <div className="h-card-quiet p-3.5">
            <p className="h-kicker">Final response</p>
            {run.final_text ? (
              <p className="mt-1.5 whitespace-pre-wrap break-words text-sm leading-relaxed text-[var(--h-ink)]">
                {run.final_text}
              </p>
            ) : (
              <p className="h-help mt-1">
                No final message was stored for this run. The stored trace below is the record returned by the API.
              </p>
            )}
          </div>
          <details className="h-technical-details">
            <summary className="flex cursor-pointer flex-wrap items-center justify-between gap-2 text-sm font-bold text-[var(--h-navy)]">
              <span>Technical details</span>
              <span className="h-help">{steps.length} step{steps.length === 1 ? "" : "s"} returned</span>
            </summary>
            {busy ? (
              <p role="status" className="h-help mt-2 flex items-center gap-2">
                <Loader2 className="size-4 animate-spin" aria-hidden /> Loading stored trace…
              </p>
            ) : steps.length === 0 ? (
              <p className="h-help mt-2">No steps were returned for this run.</p>
            ) : (
              <ol className="mt-2 space-y-2">
                {steps.map((step) => (
                  <TraceStep key={`${step.run_id}-${step.idx}`} step={step} />
                ))}
              </ol>
            )}
          </details>
        </>
      )}
    </section>
  );
}

function TraceStep({ step }: { step: AgentStep }) {
  const meta = stepMeta(step);
  const Icon = meta.icon;
  return (
    <li>
      <details className="h-trace-step">
        <summary>
          <span className="h-trace-icon" data-tone={meta.tone}>
            <Icon className="size-3.5" aria-hidden />
          </span>
          <span className="min-w-0 flex-1">
            <span className="block text-sm font-semibold text-[var(--h-navy)]">{meta.title}</span>
            <span className="h-mono block text-[0.64rem] text-[var(--h-ink-soft)]">
              Step {step.idx}
              {step.name ? ` · ${step.name}` : ""} · {timeOf(step.at)}
            </span>
          </span>
          <ChevronDown className="size-4 shrink-0 text-[var(--h-ink-soft)]" aria-hidden />
        </summary>
        <div className="px-3 py-2.5">
          <p className="h-mono whitespace-pre-wrap break-words text-xs leading-relaxed text-[var(--h-ink-soft)]">
            {step.summary || "No summary was stored for this step."}
          </p>
        </div>
      </details>
    </li>
  );
}

function OwnerOutbox() {
  const [messages, setMessages] = useState<string[]>([]);
  const [note, setNote] = useState("");
  const load = useCallback(async () => {
    const epoch = client.epoch;
    try {
      const rows = await scoped<string[]>("GET", "/owner/outbox");
      if (client.isCurrent(epoch)) setMessages(rows);
    } catch (e) { if (client.isCurrent(epoch)) setNote(errorText(e)); }
  }, []);
  useEffect(() => { const timer = setTimeout(() => { void load(); }, 0); return () => clearTimeout(timer); }, [load]);
  return (
    <section className="h-card space-y-3 p-4 sm:p-5" aria-labelledby="owner-outbox-title">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <p className="h-kicker">Owner notes</p>
          <h2 id="owner-outbox-title" className="mt-0.5 text-lg font-bold text-[var(--h-navy)]">Messages to you from the agent</h2>
          <p className="h-help mt-1">Read-backs and notices the agent left for the owner (also saved in each run&apos;s trace).</p>
        </div>
        <button type="button" className="h-btn h-btn-outline h-btn-sm" onClick={() => void load()}>
          <RefreshCw className="size-3.5" aria-hidden /> Refresh
        </button>
      </div>
      {note && <p role="alert" className="h-alert">{note}</p>}
      {messages.length === 0 ? (
        <p className="h-card-quiet p-3 text-sm text-[var(--h-ink-soft)]">No owner notes yet.</p>
      ) : (
        <ul className="space-y-2">
          {messages.map((msg, i) => (
            <li key={i} className="h-card-quiet whitespace-pre-wrap break-words p-3 text-sm leading-relaxed">{msg}</li>
          ))}
        </ul>
      )}
    </section>
  );
}
