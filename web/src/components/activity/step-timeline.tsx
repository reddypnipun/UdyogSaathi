"use client";
import { useState } from "react";
import { timeOf } from "@/lib/format";
import type { AgentStep } from "@/lib/types";
import { cn } from "@/lib/utils";
import { stepMeta, TONE_CLASSES } from "./step-meta";

export function StepTimeline({ steps }: { steps: AgentStep[] }) {
  return (
    <ol className="relative flex flex-col gap-3">
      <span aria-hidden className="absolute left-5 top-2 bottom-2 w-px bg-border" />
      {steps.map((s) => (
        <StepItem key={`${s.run_id}-${s.idx}`} step={s} />
      ))}
    </ol>
  );
}

function StepItem({ step }: { step: AgentStep }) {
  const meta = stepMeta(step);
  const tone = TONE_CLASSES[meta.tone];
  const Icon = meta.icon;
  const isBlock = step.type === "guardrail_block";
  // Tool results can be long JSON (a whole costing): show 3 lines, click to see all. Blocks always show in full.
  const long = !isBlock && step.summary.length > 160;
  const [open, setOpen] = useState(false);
  return (
    <li className="step-in relative flex gap-3">
      <span className={cn("z-10 flex size-10 shrink-0 items-center justify-center rounded-full border", tone.dot)}>
        <Icon className="size-5" />
      </span>
      <div className={cn("flex-1 min-w-0 rounded-lg border px-4 py-2.5", tone.card)}>
        <div className="flex items-baseline justify-between gap-3">
          <span className={cn("font-semibold", isBlock && "text-red-800 text-lg")}>{meta.title}</span>
          <span className="text-sm text-muted-foreground shrink-0">{timeOf(step.at)}</span>
        </div>
        <p
          className={cn(
            "mt-0.5 break-words",
            isBlock ? "text-red-900" : "text-sm text-muted-foreground font-mono",
            long && !open && "line-clamp-3"
          )}
        >
          {step.summary}
        </p>
        {long && (
          <button type="button" className="mt-1 text-sm underline" onClick={() => setOpen((o) => !o)}>
            {open ? "Show less" : "Show all"}
          </button>
        )}
      </div>
    </li>
  );
}
