"use client";
import { useEffect, useState } from "react";
import { CheckCircle2, Loader2, Send, X, XCircle } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/textarea";
import { USE_MOCKS } from "@/lib/api";
import {
  OWNER_PHONE,
  PRESETS,
  SIM_PHONES,
  approveNewest,
  confirmNewestRate,
  sendMessage,
  type SimMessageIn,
} from "@/lib/simulate";
import { cn } from "@/lib/utils";

type Outcome = { kind: "pending" | "ok" | "error"; text: string };

// Hidden demo panel (plan Y4.1). Alt+S (or the ` key) shows or hides it; Esc hides it.
// The messages go through POST /simulate/message: the same agent path as a real WhatsApp message.
export function SimulateBox() {
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [outcome, setOutcome] = useState<Outcome | null>(null);
  const [phone, setPhone] = useState(SIM_PHONES[0].phone);
  const [text, setText] = useState("");

  useEffect(() => {
    function onKey(e: KeyboardEvent) {
      const t = e.target as HTMLElement | null;
      const typing = !!t && (t.tagName === "INPUT" || t.tagName === "TEXTAREA" || t.tagName === "SELECT" || t.isContentEditable);
      if (e.altKey && e.code === "KeyS") {
        e.preventDefault();
        setOpen((o) => !o);
      } else if (e.key === "`" && !typing) {
        e.preventDefault();
        setOpen((o) => !o);
      } else if (e.key === "Escape") {
        setOpen(false);
      }
    }
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  async function run(label: string, fn: () => Promise<string>) {
    setBusy(true);
    setOutcome({ kind: "pending", text: `${label}...` });
    try {
      setOutcome({ kind: "ok", text: await fn() });
    } catch (e) {
      setOutcome({ kind: "error", text: `${label} failed: ${e instanceof Error ? e.message : String(e)}` });
    } finally {
      setBusy(false);
    }
  }

  const send = (label: string, body: SimMessageIn) =>
    run(label, async () => {
      const res = await sendMessage(body);
      return `${label}: sent. Agent run ${res.run_id} (${res.status}).`;
    });

  const press = (label: string, fn: typeof approveNewest) =>
    run(label, async () => {
      const r = await fn();
      return r.via === "dashboard" ? r.text : `${r.text} (owner button)`;
    });

  if (!open) return null;

  return (
    <div
      role="dialog"
      aria-label="Simulate box"
      className="fixed bottom-4 left-4 z-50 w-[26rem] max-h-[calc(100vh-2rem)] overflow-y-auto rounded-xl border-2 border-slate-800 bg-card shadow-2xl"
    >
      <div className="flex items-center justify-between gap-2 border-b bg-slate-900 px-4 py-2.5 text-white">
        <div>
          <div className="font-semibold">Simulate</div>
          <div className="text-xs opacity-80">Demo without WhatsApp · Alt+S to hide{USE_MOCKS ? " · mock data" : ""}</div>
        </div>
        <button type="button" aria-label="Close" className="rounded p-1 hover:bg-white/10" onClick={() => setOpen(false)}>
          <X className="size-5" />
        </button>
      </div>

      <div className="flex flex-col gap-3 p-4">
        <div className="grid grid-cols-2 gap-2">
          {PRESETS.map((p) => {
            const blocked = p.needsOwner && !OWNER_PHONE;
            return (
              <Button
                key={p.id}
                variant="outline"
                className="h-auto min-h-12 whitespace-normal py-2 text-base"
                title={p.hint}
                disabled={busy || blocked}
                onClick={() => send(p.label, p.body)}
              >
                {p.label}
              </Button>
            );
          })}
        </div>

        <div className="grid grid-cols-2 gap-2">
          <Button className="h-12 bg-emerald-600 text-base text-white hover:bg-emerald-700" disabled={busy} onClick={() => press("Confirm rate", confirmNewestRate)}>
            Confirm rate
          </Button>
          <Button className="h-12 bg-emerald-600 text-base text-white hover:bg-emerald-700" disabled={busy} onClick={() => press("Approve", approveNewest)}>
            Approve
          </Button>
        </div>

        {!OWNER_PHONE && (
          <p className="rounded-md border border-amber-300 bg-amber-50 px-3 py-2 text-sm text-amber-900">
            Owner phone not set: &quot;Owner: quote 110&quot; is off. Put the API&apos;s OWNER_PHONE in web/.env.local as
            NEXT_PUBLIC_SIM_OWNER_PHONE and restart npm run dev.
          </p>
        )}

        <form
          className="flex flex-col gap-2 border-t pt-3"
          onSubmit={(e) => {
            e.preventDefault();
            if (text.trim()) send("Message", { from_phone: phone, text });
          }}
        >
          <label htmlFor="sim-phone" className="text-sm font-medium">
            Free text from
          </label>
          <select id="sim-phone" className="rounded-md border bg-background px-3 py-2" value={phone} onChange={(e) => setPhone(e.target.value)}>
            {SIM_PHONES.map((p) => (
              <option key={p.phone} value={p.phone}>
                {p.label}
              </option>
            ))}
          </select>
          <Textarea
            aria-label="Message text"
            placeholder="Type a WhatsApp message"
            value={text}
            onChange={(e) => setText(e.target.value)}
            className="min-h-16 text-base"
          />
          <Button type="submit" disabled={busy || !text.trim()} className="self-start">
            <Send /> Send
          </Button>
        </form>

        {/* Fixed-height status line, so the panel does not jump. */}
        <div
          role="status"
          className={cn(
            "flex min-h-12 items-start gap-2 rounded-md px-3 py-2 text-sm",
            !outcome && "text-muted-foreground",
            outcome?.kind === "ok" && "bg-emerald-50 text-emerald-900",
            outcome?.kind === "pending" && "bg-sky-50 text-sky-900",
            outcome?.kind === "error" && "bg-red-50 text-red-900"
          )}
        >
          {outcome?.kind === "ok" && <CheckCircle2 className="mt-0.5 size-4 shrink-0" />}
          {outcome?.kind === "pending" && <Loader2 className="mt-0.5 size-4 shrink-0 animate-spin" />}
          {outcome?.kind === "error" && <XCircle className="mt-0.5 size-4 shrink-0" />}
          <span>{outcome?.text ?? "Pick a demo message. The agent run shows on Agent activity."}</span>
        </div>
      </div>
    </div>
  );
}
