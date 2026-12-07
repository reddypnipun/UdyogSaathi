"use client";
import Link from "next/link";
import { useState } from "react";
import { Calculator } from "lucide-react";
import { timeOf } from "@/lib/format";
import type { AgentStep } from "@/lib/types";
import { cn } from "@/lib/utils";
import { stepMeta, TONE_CLASSES } from "./step-meta";

const ENQUIRY_ID = /"enquiry_id":\s*"([^"]+)"/;

export function StepTimeline({ steps }: { steps: AgentStep[] }) {
  // The run's enquiry, read from the steps (the cost_enquiry call carries it). Used for the "Open costing" link.
  const enquiryId = steps.map((s) => ENQUIRY_ID.exec(s.summary)?.[1]).find(Boolean) ?? null;
  return (
    <ol className="relative flex flex-col gap-3">
      <span aria-hidden className="absolute left-5 top-2 bottom-2 w-px bg-border" />
      {steps.map((s) => (
        <StepItem
          key={`${s.run_id}-${s.idx}`}
          step={s}
          costingId={s.type === "tool_result" && s.name === "cost_enquiry" ? enquiryId : null}
        />
      ))}
    </ol>
  );
}

function StepItem({ step, costingId }: { step: AgentStep; costingId: string | null }) {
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
        {/* Title and time share a line when they fit; on a narrow card the time wraps under the title. */}
        <div className="flex flex-wrap items-baseline justify-between gap-x-3">
          <span className={cn("min-w-0 break-words font-semibold text-lg", isBlock && "text-red-800 text-xl")}>{meta.title}</span>
          <span className="text-sm text-muted-foreground">{timeOf(step.at)}</span>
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
        {costingId && (
          <Link
            href={`/enquiries/${encodeURIComponent(costingId)}`}
            className="mt-2 flex w-fit max-w-full items-center gap-1.5 rounded-md border bg-background px-3 py-1 text-base font-medium [overflow-wrap:anywhere] hover:bg-accent"
          >
            <Calculator className="size-4" /> Open costing
          </Link>
        )}
      </div>
    </li>
  );
}
