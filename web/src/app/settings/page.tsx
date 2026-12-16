"use client";
import { useEffect, useState } from "react";
import { CheckCircle2, Loader2, Lock } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { ErrorNote, Loading } from "@/components/state";
import { ApiError, api } from "@/lib/api";
import type { Settings } from "@/lib/types";

// Floor and cushion only (plan Y3.3). The owner types percent; the API stores fractions ("0.15").
// Range checks are the API's: a 422 message is shown as it comes back.
const toPct = (f: string) => String(Number((Number(f) * 100).toFixed(2)));
const toFrac = (p: string) => String(Number((Number(p) / 100).toFixed(4)));

export default function SettingsPage() {
  const [current, setCurrent] = useState<Settings | null>(null);
  const [floor, setFloor] = useState("");
  const [cushion, setCushion] = useState("");
  const [threshold, setThreshold] = useState(""); // price_move_threshold_pct, only when the API has it (T3.5)
  const [loadError, setLoadError] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [saved, setSaved] = useState(false);
  const [busy, setBusy] = useState(false);

  function show(s: Settings) {
    setCurrent(s);
    setFloor(toPct(s.floor_pct));
    setCushion(toPct(s.cushion_pct));
    setThreshold(s.price_move_threshold_pct != null ? toPct(s.price_move_threshold_pct) : "");
  }

  useEffect(() => {
    api
      .get<Settings>("/settings")
      .then(show)
      .catch((e) => setLoadError(e instanceof Error ? e.message : String(e)));
  }, []);

  async function save(e: React.FormEvent) {
    e.preventDefault();
    if (!current) return;
    // PUT /settings merges a partial body with the stored settings (T3.5). Only the fields the owner changed here
    // are sent, so a value saved elsewhere meanwhile is not overwritten with the one loaded earlier.
    // owner_phone is never sent: it is set on the server only.
    const changed: Partial<Settings> = {};
    const differs = (typed: string, stored: string) => Number(toFrac(typed)) !== Number(stored);
    if (differs(floor, current.floor_pct)) changed.floor_pct = toFrac(floor);
    if (differs(cushion, current.cushion_pct)) changed.cushion_pct = toFrac(cushion);
    if (current.price_move_threshold_pct != null && differs(threshold, current.price_move_threshold_pct))
      changed.price_move_threshold_pct = toFrac(threshold);
    setError(null);
    setSaved(false);
    if (Object.keys(changed).length === 0) {
      setError("Nothing changed, so nothing was saved.");
      return;
    }
    setBusy(true);
    try {
      const next = await api.put<Settings>("/settings", changed);
      show(next);
      setSaved(true);
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      if (err instanceof ApiError && err.status === 409) {
        // Someone else saved settings meanwhile; nothing of ours was saved. Show their values, then the owner retries.
        setError("Not saved: the settings were changed somewhere else just now. The latest values are shown; check them and save again.");
        api.get<Settings>("/settings").then(show).catch(() => {});
      } else if (err instanceof ApiError && err.status === 422) {
        setError(`Not saved: ${msg}`); // a rule broken, or an enquiry could not be re-costed: the API names it
      } else {
        setError(msg);
      }
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="max-w-xl space-y-5">
      <h1 className="text-3xl font-bold">Settings</h1>
      {loadError && <ErrorNote message={loadError} />}
      {!current && !loadError && <Loading label="Loading settings" />}
      {current && (
        <Card>
          <CardContent>
            <form onSubmit={save} className="space-y-5">
              <PctField
                id="floor"
                label="Floor margin"
                help="The lowest margin you accept at worst-case cost. Below it the light is red: Do not quote."
                value={floor}
                onChange={(v) => {
                  setFloor(v);
                  setSaved(false);
                }}
              />
              <PctField
                id="cushion"
                label="Cushion above the floor"
                help="Margins inside this band show amber: Proceed with care."
                value={cushion}
                onChange={(v) => {
                  setCushion(v);
                  setSaved(false);
                }}
              />
              {current.price_move_threshold_pct != null && (
                <PctField
                  id="threshold"
                  label="Price move alert"
                  help="Alert me when a material's average monthly rate moves at least this much, up or down. Not used in costing."
                  value={threshold}
                  onChange={(v) => {
                    setThreshold(v);
                    setSaved(false);
                  }}
                />
              )}
              <div>
                <div className="flex items-center gap-2 text-base font-medium">
                  <Lock className="size-4" /> Owner&apos;s WhatsApp number
                </div>
                <div className="mt-1 text-2xl font-bold tabular-nums tracking-wide">
                  {current.owner_phone || <span className="text-base font-normal text-muted-foreground">not set</span>}
                </div>
                <p className="mt-1 text-sm text-muted-foreground">
                  Hidden for safety and cannot be changed here. It is set on the server.
                </p>
              </div>
              {error && <ErrorNote message={error} />}
              {saved && (
                <div className="flex items-center gap-2 text-green-800">
                  <CheckCircle2 className="size-5" /> Saved. Open enquiries were costed again with the new values.
                </div>
              )}
              <Button type="submit" size="lg" disabled={busy}>
                {busy && <Loader2 className="animate-spin" />} Save
              </Button>
            </form>
          </CardContent>
        </Card>
      )}
    </div>
  );
}

function PctField({
  id,
  label,
  help,
  value,
  onChange,
}: {
  id: string;
  label: string;
  help: string;
  value: string;
  onChange: (v: string) => void;
}) {
  return (
    <div>
      <label htmlFor={id} className="block text-base font-medium">
        {label}
      </label>
      <div className="mt-1 flex items-center gap-2">
        <input
          id={id}
          type="number"
          inputMode="decimal"
          step={0.1}
          required
          className="w-32 rounded-md border bg-background px-3 py-2 text-2xl font-bold tabular-nums"
          value={value}
          onChange={(e) => onChange(e.target.value)}
        />
        <span className="text-2xl font-bold">%</span>
      </div>
      <p className="mt-1 text-sm text-muted-foreground">{help}</p>
    </div>
  );
}
