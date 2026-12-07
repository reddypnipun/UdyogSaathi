"use client";
import { Badge } from "@/components/ui/badge";
import { timeOf } from "@/lib/format";
import type { AgentRun } from "@/lib/types";
import { cn } from "@/lib/utils";
import { RUN_STATUS } from "./step-meta";

export function RunList({
  runs,
  selectedId,
  onSelect,
}: {
  runs: AgentRun[];
  selectedId: string | null;
  onSelect: (id: string) => void;
}) {
  return (
    <ul className="flex flex-col gap-2">
      {runs.map((r) => {
        const st = RUN_STATUS[r.status] ?? RUN_STATUS.error;
        return (
          <li key={r.id}>
            <button
              onClick={() => onSelect(r.id)}
              className={cn(
                "w-full text-left rounded-lg border px-3 py-3 transition-colors",
                r.id === selectedId ? "border-primary bg-accent ring-2 ring-primary/20" : "bg-card hover:bg-accent"
              )}
            >
              <div className="flex flex-wrap items-center justify-between gap-x-2">
                <span className="font-semibold">{r.id}</span>
                <span className="text-sm text-muted-foreground">{timeOf(r.started_at)}</span>
              </div>
              <Badge variant="outline" className={cn("mt-1.5 max-w-full whitespace-normal text-sm", st.className)}>
                {st.label}
              </Badge>
              {r.final_text && <p className="mt-1.5 text-sm text-muted-foreground line-clamp-2">{r.final_text}</p>}
            </button>
          </li>
        );
      })}
    </ul>
  );
}
