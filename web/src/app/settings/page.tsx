"use client";
import { useEffect, useState } from "react";
import { CheckCircle2, Loader2, Lock } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { ErrorNote, Loading } from "@/components/state";
import { api } from "@/lib/api";
import type { Settings } from "@/lib/types";

// Floor and cushion only (plan Y3.3). The owner types percent; the API stores fractions ("0.15").
// Range checks are the API's: a 422 message is shown as it comes back.
const toPct = (f: string) => String(Number((Number(f) * 100).toFixed(2)));
const toFrac = (p: string) => String(Number((Number(p) / 100).toFixed(4)));

export default function SettingsPage() {
  const [current, setCurrent] = useState<Settings | null>(null);
  const [floor, setFloor] = useState("");
  const [cushion, setCushion] = useState("");
  const [loadError, setLoadError] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [saved, setSaved] = useState(false);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    api
      .get<Settings>("/settings")
      .then((s) => {
        setCurrent(s);
        setFloor(toPct(s.floor_pct));
        setCushion(toPct(s.cushion_pct));
      })
      .catch((e) => setLoadError(e instanceof Error ? e.message : String(e)));
  }, []);

  async function save(e: React.FormEvent) {
    e.preventDefault();
    if (!current) return;
    setBusy(true);
    setError(null);
    setSaved(false);
    try {
      // PUT /settings takes the rest of Settings unchanged; only floor and cushion change here.
      // owner_phone: Tarang's API masks it (e.g. "91******0021") and keeps the stored number, so a masked value is
      // left out. An unmasked one (an API without that change) is sent back as it came: that API stores the body as
      // given, and leaving it out there would reset the owner's number to "".
      const { owner_phone, ...rest } = current;
      const next = await api.put<Settings>("/settings", {
        ...rest,
        ...(owner_phone.includes("*") ? {} : { owner_phone }),
        floor_pct: toFrac(floor),
        cushion_pct: toFrac(cushion),
      });
      setCurrent(next);
      setFloor(toPct(next.floor_pct));
      setCushion(toPct(next.cushion_pct));
      setSaved(true);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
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
                help="Margins inside this band show amber: Go with care."
                value={cushion}
                onChange={(v) => {
                  setCushion(v);
                  setSaved(false);
                }}
              />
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
                  <CheckCircle2 className="size-5" /> Saved. The costing light uses the new values from now on.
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
