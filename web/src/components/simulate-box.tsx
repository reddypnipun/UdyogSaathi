"use client";
import { useEffect, useState } from "react";
import { CheckCircle2, Loader2, Send, X, XCircle } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/textarea";
import { USE_MOCKS, api } from "@/lib/api";
import { useCapabilities } from "@/lib/capabilities";
import { dateOf } from "@/lib/format";
import { OWNER_PHONE, PRESETS, SIM_PHONES, pressButton, sendMessage, type SimMessageIn } from "@/lib/simulate";
import type { ApprovalRequest, Party, RateRow } from "@/lib/types";
import { usePoll } from "@/lib/use-poll";
import { cn } from "@/lib/utils";

type Outcome = { kind: "pending" | "ok" | "error"; text: string };

// Only when GET /capabilities says simulation is open (never in Assisted WhatsApp, a configuration error, or while the
// mode is unknown): no simulated controls that could not work, and no Alt+S shortcut either.
export function SimulateBox() {
  const { caps } = useCapabilities();
  return caps?.simulation ? <SimulateBoxPanel /> : null;
}

// Hidden demo panel (plan Y4.1). Alt+S (or the ` key) shows or hides it; Esc hides it; the small "Simulate" button
// in the bottom-right corner opens it too. Messages go through POST /simulate/message (the same agent path as a
// real WhatsApp message); owner buttons go through POST /simulate/button only, for the rate or approval picked here.
function SimulateBoxPanel() {
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [outcome, setOutcome] = useState<Outcome | null>(null);
  const [phone, setPhone] = useState(SIM_PHONES[0].phone);
  const [text, setText] = useState("");

  useEffect(() => {
    function onKey(e: KeyboardEvent) {
      const t = e.target as HTMLElement | null;
      const typing = !!t && (t.tagName === "INPUT" || t.tagName === "TEXTAREA" || t.tagName === "SELECT" || t.isContentEditable);
      if (e.altKey && (e.code === "KeyS" || e.key.toLowerCase() === "s")) {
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

  async function run(label: string, fn: () => Promise<{ ok: boolean; text: string }>) {
    setBusy(true);
    setOutcome({ kind: "pending", text: `${label}...` });
    try {
      const r = await fn();
      setOutcome({ kind: r.ok ? "ok" : "error", text: r.text });
    } catch (e) {
      setOutcome({ kind: "error", text: `${label} failed: ${e instanceof Error ? e.message : String(e)}` });
    } finally {
      setBusy(false);
    }
  }

  const send = (label: string, body: SimMessageIn) =>
    run(label, async () => {
      const res = await sendMessage(body);
      return { ok: true, text: `${label}: sent. Agent run ${res.run_id} (${res.status}). Follow it on Agent activity.` };
    });

  // A small button in the bottom-right corner (the left one has the Next.js dev badge) opens it too, for browsers or
  // keyboards where the shortcut does not reach the page.
  if (!open)
    return (
      <button
        type="button"
        onClick={() => setOpen(true)}
        title="Open the Simulate box (Alt+S or `)"
        className="fixed bottom-20 right-5 z-30 rounded-full border bg-card/80 px-3 py-1.5 text-xs text-muted-foreground opacity-60 shadow-sm hover:opacity-100"
      >
        Simulate
      </button>
    );

  return (
    <div
      role="dialog"
      aria-label="Simulate box"
      className="fixed bottom-4 left-4 z-50 w-[26rem] max-h-[calc(100vh-2rem)] overflow-y-auto rounded-xl border-2 border-slate-800 bg-card shadow-2xl"
    >
      <div className="flex items-center justify-between gap-2 border-b bg-slate-900 px-4 py-2.5 text-white">
        <div>
          <div className="font-semibold">Simulate</div>
          <div className="text-xs opacity-80">
            Demo without WhatsApp (dry run: nothing really goes out) · Alt+S to hide{USE_MOCKS ? " · mock data" : ""}
          </div>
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

        {!OWNER_PHONE && (
          <p className="rounded-md border border-amber-300 bg-amber-50 px-3 py-2 text-sm text-amber-900">
            Owner phone not set: owner messages and owner buttons are off. Put the API&apos;s OWNER_PHONE in
            web/.env.local as NEXT_PUBLIC_SIM_OWNER_PHONE and restart npm run dev.
          </p>
        )}

        {OWNER_PHONE && <OwnerActions busy={busy} run={run} />}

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

// The owner's buttons, for one rate or one approval the owner picked and checked. Never "the newest".
function OwnerActions({
  busy,
  run,
}: {
  busy: boolean;
  run: (label: string, fn: () => Promise<{ ok: boolean; text: string }>) => Promise<void>;
}) {
  const rates = usePoll(() => api.get<RateRow[]>("/rates?include_unconfirmed=true"), 3000);
  const approvals = usePoll(() => api.get<ApprovalRequest[]>("/approvals?status=pending"), 3000);
  const [names, setNames] = useState<Record<string, string>>({});
  const [rateId, setRateId] = useState("");
  const [apprId, setApprId] = useState("");
  const [checkedRate, setCheckedRate] = useState(false);
  const [checkedAppr, setCheckedAppr] = useState(false);

  useEffect(() => {
    api
      .get<Party[]>("/parties")
      .then((ps) => setNames(Object.fromEntries(ps.map((p) => [p.id, p.name]))))
      .catch(() => {}); // ids are shown instead
  }, []);

  const waiting = (rates.data ?? []).filter((r) => !r.confirmed_by_owner && !r.rejected_by_owner);
  const pending = approvals.data ?? [];
  const rate = waiting.find((r) => r.id === rateId) ?? null;
  const appr = pending.find((a) => a.id === apprId) ?? null;
  const who = (id?: string | null) => (id ? names[id] ?? id : "nobody on file");

  const press = (label: string, buttonId: string, after: () => void) =>
    run(label, async () => {
      const r = await pressButton(buttonId);
      after();
      rates.refresh();
      approvals.refresh();
      return r;
    });

  return (
    <div className="flex flex-col gap-3 border-t pt-3">
      <section className="flex flex-col gap-2">
        <label htmlFor="sim-rate" className="text-sm font-medium">
          Owner: confirm a rate ({waiting.length} waiting)
        </label>
        {rates.error && <p className="text-sm text-red-700">Could not load rates: {rates.error}</p>}
        <select
          id="sim-rate"
          className="rounded-md border bg-background px-3 py-2"
          value={rate ? rateId : ""}
          onChange={(e) => {
            setRateId(e.target.value);
            setCheckedRate(false);
          }}
        >
          <option value="">Pick a rate...</option>
          {waiting.map((r) => (
            <option key={r.id} value={r.id}>
              {r.id} · {r.party_name ?? who(r.party_id)} · {r.material}
            </option>
          ))}
        </select>
        {rate && (
          <div className="rounded-md border bg-muted/40 px-3 py-2 text-sm">
            <div className="font-semibold">
              {rate.party_name ?? who(rate.party_id)}: {rate.material}
            </div>
            <div>
              Rs {rate.rate_per_kg_ex_gst}/kg before GST · {rate.basis === "delivered" ? "Delivered" : "Ex-works"} · valid until{" "}
              {dateOf(rate.valid_until)}
            </div>
            <label className="mt-2 flex items-center gap-2">
              <input type="checkbox" checked={checkedRate} onChange={(e) => setCheckedRate(e.target.checked)} />
              I checked every line of this rate
            </label>
            <div className="mt-2 flex gap-2">
              <Button
                size="sm"
                className="bg-emerald-600 text-white hover:bg-emerald-700"
                disabled={busy || !checkedRate}
                onClick={() => press("Confirm rate", `confirm_rate:${rate.id}`, () => setCheckedRate(false))}
              >
                Confirm {rate.id}
              </Button>
              <Button
                size="sm"
                variant="outline"
                disabled={busy || !checkedRate}
                onClick={() => press("Wrong rate", `reject_rate:${rate.id}`, () => setCheckedRate(false))}
              >
                Wrong
              </Button>
            </div>
          </div>
        )}
      </section>

      <section className="flex flex-col gap-2">
        <label htmlFor="sim-appr" className="text-sm font-medium">
          Owner: approve a message ({pending.length} waiting)
        </label>
        {approvals.error && <p className="text-sm text-red-700">Could not load approvals: {approvals.error}</p>}
        <select
          id="sim-appr"
          className="rounded-md border bg-background px-3 py-2"
          value={appr ? apprId : ""}
          onChange={(e) => {
            setApprId(e.target.value);
            setCheckedAppr(false);
          }}
        >
          <option value="">Pick an approval...</option>
          {pending.map((a) => (
            <option key={a.id} value={a.id}>
              {a.id} · {a.action} · to {who(a.to_party_id)}
            </option>
          ))}
        </select>
        {appr && (
          <div className="rounded-md border bg-muted/40 px-3 py-2 text-sm">
            <div className="font-semibold">To {who(appr.to_party_id)}, exactly:</div>
            <div className="mt-1 whitespace-pre-wrap rounded-md bg-[#d9fdd3] px-3 py-2">{appr.preview_text}</div>
            <label className="mt-2 flex items-center gap-2">
              <input type="checkbox" checked={checkedAppr} onChange={(e) => setCheckedAppr(e.target.checked)} />
              I read this exact message
            </label>
            <div className="mt-2 flex gap-2">
              <Button
                size="sm"
                className="bg-emerald-600 text-white hover:bg-emerald-700"
                disabled={busy || !checkedAppr}
                onClick={() => press("Approve", `approve:${appr.id}`, () => setCheckedAppr(false))}
              >
                Approve {appr.id}
              </Button>
              <Button
                size="sm"
                variant="outline"
                disabled={busy || !checkedAppr}
                onClick={() => press("Reject", `reject:${appr.id}`, () => setCheckedAppr(false))}
              >
                Reject
              </Button>
            </div>
          </div>
        )}
      </section>
    </div>
  );
}
