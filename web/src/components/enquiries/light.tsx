import { CheckCircle2, OctagonX, TriangleAlert } from "lucide-react";
import type { Light } from "@/lib/types";
import { cn } from "@/lib/utils";

// Light is always colour + icon + word (plan, design rule 1). Never colour alone.
export const LIGHT_META: Record<Light, { word: string; hint: string; icon: typeof CheckCircle2; box: string; text: string }> = {
  green: {
    word: "Green — Good to quote",
    hint: "Safe margin at this price.",
    icon: CheckCircle2,
    box: "border-green-600 bg-green-50",
    text: "text-green-800",
  },
  amber: {
    word: "Amber — Proceed with care",
    hint: "Above the floor, but inside the cushion.",
    icon: TriangleAlert,
    box: "border-amber-500 bg-amber-50",
    text: "text-amber-900",
  },
  red: {
    word: "Red — Do not quote",
    hint: "Below the floor at worst-case cost.",
    icon: OctagonX,
    box: "border-red-600 bg-red-50",
    text: "text-red-800",
  },
};

export function LightPill({ light, className }: { light: Light; className?: string }) {
  const m = LIGHT_META[light];
  const Icon = m.icon;
  return (
    <span className={cn("inline-flex items-center gap-1.5 rounded-full border px-2.5 py-0.5 text-sm font-semibold", m.box, m.text, className)}>
      <Icon className="size-4" /> {m.word}
    </span>
  );
}
