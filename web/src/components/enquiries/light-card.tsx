import { Loader2 } from "lucide-react";
import type { PricePoint } from "@/lib/types";
import { cn } from "@/lib/utils";
import { pct, rs } from "./fmt";
import { LIGHT_META } from "./light";

// The big light at the price on the slider. Every number here comes from GET /enquiries/{id}/price.
export function LightCard({ point, busy, label }: { point: PricePoint | null; busy: boolean; label: string }) {
  if (!point) {
    return (
      // Same height as the light below, so the page does not jump when the first answer arrives.
      <div className="min-h-[14.5rem] rounded-xl border-4 border-dashed px-6 py-8 text-muted-foreground flex items-center gap-3 text-lg">
        {busy && <Loader2 className="size-6 animate-spin" />} Checking the price...
      </div>
    );
  }
  const m = LIGHT_META[point.light];
  const Icon = m.icon;
  return (
    <div className={cn("rounded-xl border-4 px-6 py-5 transition-colors", m.box)} role="status" aria-live="polite">
      <div className="flex items-center gap-5">
        <Icon className={cn("size-20 shrink-0", m.text)} aria-hidden />
        <div className="min-w-0">
          <div className="text-sm text-muted-foreground">{label}</div>
          <div className={cn("text-5xl font-extrabold leading-tight", m.text)}>{m.word}</div>
          <div className={cn("text-base", m.text)}>{m.hint}</div>
        </div>
        {busy && <Loader2 className="ml-auto size-5 animate-spin text-muted-foreground" />}
      </div>
      <div className="mt-4 grid grid-cols-3 gap-4 text-center">
        <Stat label="Price per piece" value={rs(point.price)} />
        <Stat label="Profit per piece (worst case)" value={rs(point.profit_per_piece)} />
        <Stat label="Margin" value={pct(point.margin_pct)} />
      </div>
    </div>
  );
}

function Stat({ label, value }: { label: string; value: string }) {
  return (
    <div className="rounded-lg bg-white/70 px-3 py-2">
      <div className="text-2xl font-bold tabular-nums">{value}</div>
      <div className="text-xs text-muted-foreground">{label}</div>
    </div>
  );
}
