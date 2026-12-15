"use client";
// Business settings (baseline settings page, workspace-scoped): floor/cushion/threshold percentages.
// Saving re-costs every costed enquiry server-side (engine maths only); pending approvals re-derive their
// binding at decide/link time, so a settings change cannot let a stale price bypass current guardrails.
import { useEffect, useState } from "react";
import { CheckCircle2, Loader2, Lock } from "lucide-react";
import { ApiError } from "@/lib/api-error";
import type { Settings } from "@/lib/types";
import { errorText, scoped } from "./shared";

const toPct = (f: string) => String(Number((Number(f) * 100).toFixed(2)));
const toFrac = (p: string) => String(Number((Number(p) / 100).toFixed(4)));

export function SettingsScreen() {
  const [current, setCurrent] = useState<Settings | null>(null);
  const [floor, setFloor] = useState("");
  const [cushion, setCushion] = useState("");
  const [threshold, setThreshold] = useState("");
  const [loadError, setLoadError] = useState("");
  const [error, setError] = useState("");
  const [saved, setSaved] = useState(false);
  const [busy, setBusy] = useState(false);

  function show(s: Settings) {
    setCurrent(s);
    setFloor(toPct(s.floor_pct));
    setCushion(toPct(s.cushion_pct));
    setThreshold(s.price_move_threshold_pct != null ? toPct(s.price_move_threshold_pct) : "");
  }

  useEffect(() => {
    const timer = setTimeout(() => {
      void scoped<Settings>("GET", "/settings")
        .then(show)
        .catch((e) => setLoadError(errorText(e)));
    }, 0);
    return () => clearTimeout(timer);
  }, []);

  async function save(e: React.FormEvent) {
    e.preventDefault();
    if (!current) return;
    const changed: Record<string, string> = {};
    const differs = (typed: string, stored: string) => Number(toFrac(typed)) !== Number(stored);
    if (differs(floor, current.floor_pct)) changed.floor_pct = toFrac(floor);
    if (differs(cushion, current.cushion_pct)) changed.cushion_pct = toFrac(cushion);
    if (current.price_move_threshold_pct != null && differs(threshold, current.price_move_threshold_pct))
      changed.price_move_threshold_pct = toFrac(threshold);
    setError("");
    setSaved(false);
    if (Object.keys(changed).length === 0) {
      setError("Nothing changed, so nothing was saved.");
      return;
    }
    setBusy(true);
    try {
      // PUT merges a partial body server-side; owner_phone is never sent (server-set, shown masked).
      const next = await scoped<Settings>("PUT", "/settings", changed);
      show(next);
      setSaved(true);
    } catch (err) {
      if (err instanceof ApiError && err.status === 409) {
        setError("Not saved: the settings were changed somewhere else just now. The latest values are shown; check them and save again.");
        void scoped<Settings>("GET", "/settings").then(show).catch(() => {});
      } else if (err instanceof ApiError && err.status === 422) {
        setError(`Not saved: ${err.message}`);
      } else {
        setError(errorText(err));
      }
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="max-w-xl space-y-5">
      <header className="space-y-1.5">
        <p className="h-kicker">Workspace settings · owner only</p>
        <h1 className="h-title">Pricing settings</h1>
        <p className="h-subtitle">These margins drive every costing, price point and traffic light in this workspace.</p>
      </header>
      {loadError && <p role="alert" className="h-alert">{loadError}</p>}
      {!current && !loadError && (
        <p role="status" className="h-help flex items-center gap-2">
          <Loader2 className="size-4 animate-spin" aria-hidden /> Loading settings…
        </p>
      )}
      {current && (
        <section className="h-card p-4 sm:p-5" aria-label="Pricing settings form">
          <form onSubmit={(e) => void save(e)} noValidate className="space-y-5">
            <PctField id="floor" label="Floor margin" help="The lowest margin you accept at worst-case cost. Below it the light is red: Do not quote." value={floor} onChange={(v) => { setFloor(v); setSaved(false); }} />
            <PctField id="cushion" label="Cushion above the floor" help="Margins inside this band show amber: Go with care." value={cushion} onChange={(v) => { setCushion(v); setSaved(false); }} />
            {current.price_move_threshold_pct != null && (
              <PctField id="threshold" label="Price move alert" help="Alert me when a material's average monthly rate moves at least this much, up or down. Not used in costing." value={threshold} onChange={(v) => { setThreshold(v); setSaved(false); }} />
            )}
            <div>
              <div className="flex items-center gap-2 text-sm font-bold text-[var(--h-navy)]">
                <Lock className="size-4" aria-hidden /> Owner&apos;s WhatsApp number
              </div>
              <div className="h-tabular mt-1 text-xl font-bold tracking-wide text-[var(--h-navy)]">
                {current.owner_phone || <span className="text-sm font-normal text-[var(--h-ink-soft)]">not set</span>}
              </div>
              <p className="h-help mt-1">Hidden for safety and cannot be changed here; it is set in Contacts (owner business contact).</p>
            </div>
            {error && <p role="alert" className="h-alert">{error}</p>}
            {saved && (
              <p role="status" className="flex items-center gap-2 text-sm font-semibold text-[var(--h-success)]">
                <CheckCircle2 className="size-4" aria-hidden /> Saved. Costed enquiries were calculated again with the new values.
              </p>
            )}
            <button type="submit" className="h-btn h-btn-primary" disabled={busy} aria-busy={busy}>
              {busy && <Loader2 className="size-4 animate-spin" aria-hidden />} Save settings
            </button>
          </form>
        </section>
      )}
    </div>
  );
}

function PctField({ id, label, help, value, onChange }: { id: string; label: string; help: string; value: string; onChange: (v: string) => void }) {
  return (
    <div>
      <label htmlFor={id} className="h-label">{label}</label>
      <div className="flex items-center gap-2">
        <input id={id} type="number" inputMode="decimal" step={0.1} required className="h-input h-tabular w-32 text-xl font-bold" value={value} onChange={(e) => onChange(e.target.value)} />
        <span aria-hidden>%</span>
      </div>
      <p className="h-help mt-1">{help}</p>
    </div>
  );
}
