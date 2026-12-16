"use client";
import { rs } from "./fmt";

// Range is half the floor to stretch + 10%, so loss-making prices can be tested on the slider itself
// (and typed in the manual input). Only the slider's ends are worked out here, for display; profit,
// margin and the light at any price come from GET /enquiries/{id}/price.
export function PriceSlider({
  floor,
  stretch,
  value,
  onChange,
}: {
  floor: string;
  stretch: string;
  value: string;
  onChange: (v: string) => void;
}) {
  const min = Math.max(1, Math.floor(Number(floor) * 0.5));
  const max = Math.ceil(Number(stretch) * 1.1);
  return (
    <div>
      <label htmlFor="price-slider" className="flex items-baseline justify-between">
        <span className="text-base font-medium">Try a price per piece</span>
        <span className="text-3xl font-bold tabular-nums">{rs(value)}</span>
      </label>
      <input
        id="price-slider"
        type="range"
        min={min}
        max={max}
        step={0.5}
        value={Number(value)}
        onChange={(e) => onChange(Number(e.target.value).toFixed(2))}
        className="mt-3 w-full accent-slate-800 h-3"
      />
      <div className="flex justify-between text-sm text-muted-foreground tabular-nums">
        <span>{rs(min)}</span>
        <span>{rs(max)}</span>
      </div>
    </div>
  );
}
