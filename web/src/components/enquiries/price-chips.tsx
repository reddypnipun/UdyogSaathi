import { Lock } from "lucide-react";
import type { PricePoint } from "@/lib/types";
import { cn } from "@/lib/utils";
import { rs } from "./fmt";
import { LightPill } from "./light";

const LABEL: Record<string, string> = { floor: "Floor (walk-away)", suggested: "Suggested", stretch: "Stretch" };

// Floor / Suggested / Stretch from the costing result. Clicking a chip moves the slider there.
// The floor is the walk-away price: labelled "Owner only", never on anything that looks like a quote.
export function PriceChips({ points, onPick }: { points: PricePoint[]; onPick: (price: string) => void }) {
  const chips = ["floor", "suggested", "stretch"]
    .map((n) => points.find((p) => p.name === n))
    .filter((p): p is PricePoint => !!p);
  return (
    <div className="grid gap-3 sm:grid-cols-3">
      {chips.map((p) => {
        const owner = p.name === "floor";
        return (
          <button
            key={p.name}
            type="button"
            onClick={() => onPick(p.price)}
            className={cn(
              "rounded-lg border-2 px-4 py-3 text-left hover:bg-accent",
              owner && "border-dashed border-slate-500 bg-slate-50"
            )}
          >
            <div className="flex items-center justify-between gap-2">
              <span className="text-sm font-medium">{LABEL[p.name]}</span>
              {owner && (
                <span className="inline-flex items-center gap-1 rounded bg-slate-800 px-1.5 py-0.5 text-xs font-semibold text-white">
                  <Lock className="size-3" /> Owner only
                </span>
              )}
            </div>
            <div className="text-2xl font-bold tabular-nums">{rs(p.price)}</div>
            <div className="text-sm text-muted-foreground">Profit {rs(p.profit_per_piece)} / piece</div>
            <LightPill light={p.light} className="mt-2" />
          </button>
        );
      })}
    </div>
  );
}
