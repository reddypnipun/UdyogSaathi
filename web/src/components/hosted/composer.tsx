"use client";
// Reusable agent composer. Voice input and market context are future-facing slots: when a parent has no real
// feature to plug in it passes nothing, so no dead or decorative control is rendered here.
import type { FormEvent, ReactNode, Ref } from "react";
import { ArrowUpRight, Loader2 } from "lucide-react";

export interface AgentComposerProps {
  id: string;
  value: string;
  onChange: (value: string) => void;
  onSubmit: (event: FormEvent<HTMLFormElement>) => void;
  busy: boolean;
  submitLabel: string;
  busyLabel: string;
  hint?: string;
  placeholder?: string;
  maxLength?: number;
  disabled?: boolean;
  inputRef?: Ref<HTMLTextAreaElement>;
  /** Slot for a real voice control later. Rendered only when supplied; never a placeholder button. */
  voiceAccessory?: ReactNode;
  /** Slot for real market context later. Rendered only when supplied; never invented data. */
  marketContext?: ReactNode;
  footerStart?: ReactNode;
}

export function AgentComposer({
  id,
  value,
  onChange,
  onSubmit,
  busy,
  submitLabel,
  busyLabel,
  hint,
  placeholder = "Type an instruction for the agent…",
  maxLength = 3000,
  disabled = false,
  inputRef,
  voiceAccessory,
  marketContext,
  footerStart,
}: AgentComposerProps) {
  const canSubmit = !busy && !disabled && value.trim().length > 0;

  return (
    <form onSubmit={onSubmit} className="h-composer">
      {marketContext && <div className="border-b border-dashed border-[var(--h-line)] px-4 py-3">{marketContext}</div>}
      <label htmlFor={id} className="sr-only">
        Instruction for the agent
      </label>
      <textarea
        id={id}
        ref={inputRef}
        value={value}
        onChange={(event) => onChange(event.target.value)}
        placeholder={placeholder}
        required
        maxLength={maxLength}
        rows={4}
        aria-describedby={hint ? `${id}-hint` : undefined}
      />
      <div className="flex flex-col gap-2 border-t border-[var(--h-line)] px-4 py-3 sm:flex-row sm:items-center sm:justify-between">
        <div className="min-w-0 w-full flex-1">
          {footerStart}
          {hint && (
            <p id={`${id}-hint`} className="h-help max-w-xl">
              {hint}
            </p>
          )}
        </div>
        <div className="flex flex-wrap items-center justify-end gap-2">
          {voiceAccessory}
          <span className="h-mono hidden text-[0.68rem] text-[var(--h-ink-soft)] sm:inline" aria-hidden>
            {value.length}/{maxLength}
          </span>
          <button type="submit" className="h-btn h-btn-primary" disabled={!canSubmit} aria-busy={busy}>
            {busy ? <Loader2 className="size-4 animate-spin" aria-hidden /> : <ArrowUpRight className="size-4" aria-hidden />}
            {busy ? busyLabel : submitLabel}
          </button>
        </div>
      </div>
    </form>
  );
}
