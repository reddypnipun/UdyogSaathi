import type { CostLine } from "@/lib/types";
import { pct, rs } from "./fmt";

const COLOURS = ["bg-slate-700", "bg-sky-600", "bg-teal-500", "bg-violet-500", "bg-orange-400"];

// Simple stacked bar: each segment grows by its per-piece amount (flex-grow), so the browser does no sums.
export function BreakdownBar({ lines }: { lines: CostLine[] }) {
  const shown = lines.filter((l) => Number(l.per_piece) > 0);
  return (
    <div>
      <div className="flex h-8 w-full overflow-hidden rounded-md border" aria-hidden>
        {shown.map((l, i) => (
          <div key={l.label} className={COLOURS[i % COLOURS.length]} style={{ flexGrow: Number(l.per_piece) }} title={l.label} />
        ))}
      </div>
      <ul className="mt-3 space-y-1.5">
        {lines.map((l) => {
          const i = shown.indexOf(l);
          return (
            <li key={l.label} className="flex items-start gap-2 text-sm">
              <span className={`mt-1 size-3 shrink-0 rounded-sm ${i >= 0 ? COLOURS[i % COLOURS.length] : "border bg-white"}`} />
              <span className="flex-1">
                {l.label}
                {Number(l.buffer_pct) > 0 && (
                  <span className="ml-2 text-amber-800">(+{pct(l.buffer_pct)} safety buffer in worst case)</span>
                )}
              </span>
              <span className="font-semibold tabular-nums">{rs(l.per_piece)}</span>
            </li>
          );
        })}
      </ul>
    </div>
  );
}
