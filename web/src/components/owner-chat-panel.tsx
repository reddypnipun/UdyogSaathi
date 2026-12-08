"use client";
import { useEffect, useRef, useState } from "react";
import { ApiError, api } from "@/lib/api";
import { type ButtonResult, OWNER_MASKED, OWNER_PHONE, pressButton } from "@/lib/simulate";
import type { ApprovalRequest, OwnerOutbox, RateRow, SimOutboxMessage } from "@/lib/types";
import { usePoll } from "@/lib/use-poll";

// open: ids of approvals still pending and rates still undecided, read just after the messages (so never older
// than them); null = could not be read, and the buttons stay usable (the API decides and answers 409).
type Feed =
  | { mode: "simulate"; messages: SimOutboxMessage[]; open: Set<string> | null }
  | { mode: "notes"; messages: string[]; why: string };

async function openIds(): Promise<Set<string> | null> {
  try {
    const [approvals, rates] = await Promise.all([
      api.get<ApprovalRequest[]>("/approvals?status=pending"),
      api.get<RateRow[]>("/rates?include_unconfirmed=true"),
    ]);
    return new Set([
      ...approvals.map((a) => a.id),
      ...rates.filter((r) => !r.confirmed_by_owner && !r.rejected_by_owner).map((r) => r.id),
    ]);
  } catch {
    return null;
  }
}

// Phone-shaped panel: the owner's WhatsApp.
// Simulation on (API: SIMULATE_ENABLED=1, dry run): the messages the app would have sent the owner, from
// GET /simulate/outbox, with their real buttons. A button asks for a second tap, then goes to POST /simulate/button
// (the WhatsApp button handler). Buttons of a rate or approval already decided are shown disabled.
// The outbox lists every simulated recipient; keeping only those whose masked number matches the configured owner
// (last 4 digits) is a local demo display filter, not authentication or privacy isolation.
// Simulation off (404): the agent's notes to the owner from GET /owner/outbox, read-only, and the panel says so.
export function OwnerChatPanel() {
  const feed = usePoll<Feed>(async () => {
    try {
      const all = await api.get<SimOutboxMessage[]>("/simulate/outbox");
      const open = await openIds();
      return { mode: "simulate", messages: OWNER_MASKED ? all.filter((m) => m.to === OWNER_MASKED) : [], open };
    } catch (e) {
      if (!(e instanceof ApiError && e.status === 404)) throw e;
      const notes = await api.get<OwnerOutbox>("/owner/outbox");
      return { mode: "notes", messages: notes, why: "Simulation is off on the API: showing the agent's notes only, without buttons." };
    }
  });
  const data = feed.data;
  const endRef = useRef<HTMLDivElement>(null);
  const count = data?.messages.length ?? 0;
  useEffect(() => {
    endRef.current?.scrollIntoView({ behavior: "smooth", block: "end" });
  }, [count]);

  return (
    <div className="mx-auto w-full max-w-sm rounded-[2rem] border-8 border-slate-900 bg-slate-900 shadow-xl">
      <div className="rounded-t-[1.4rem] bg-emerald-800 px-4 py-3 text-white">
        <div className="font-semibold">UdyogSaathi agent</div>
        <div className="text-xs opacity-80">
          Owner&apos;s WhatsApp{data?.mode === "simulate" ? " (simulated, dry run)" : ""}
        </div>
      </div>
      <div className="h-[min(28rem,calc(100vh-14rem))] min-h-64 overflow-y-auto bg-[#efeae2] px-3 py-3 rounded-b-[1.4rem] flex flex-col gap-2">
        {!data && !feed.error && <p className="text-sm text-slate-500 text-center mt-8">Loading messages...</p>}
        {feed.error && <p className="text-sm text-red-700">{data ? "Not refreshed: " : ""}{feed.error}</p>}
        {data?.mode === "notes" && <p className="text-xs text-slate-600">{data.why}</p>}
        {data?.mode === "simulate" && !OWNER_PHONE && (
          <p className="text-xs text-slate-600">Set NEXT_PUBLIC_SIM_OWNER_PHONE (the API&apos;s OWNER_PHONE) to see the owner&apos;s messages.</p>
        )}
        {data?.messages.length === 0 && <p className="text-sm text-slate-500 text-center mt-8">No messages yet</p>}
        {data?.mode === "simulate" && data.messages.map((m) => <Bubble key={m.seq} msg={m} open={data.open} />)}
        {data?.mode === "notes" &&
          data.messages.map((m, i) => (
            <div key={i} className="step-in max-w-[85%] self-start rounded-lg rounded-tl-none bg-white px-3 py-2 text-base shadow-sm whitespace-pre-wrap">
              {m}
            </div>
          ))}
        <div ref={endRef} />
      </div>
    </div>
  );
}

function Bubble({ msg, open }: { msg: SimOutboxMessage; open: Set<string> | null }) {
  const [armed, setArmed] = useState<string | null>(null); // the button waiting for its second tap
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState<ButtonResult | null>(null);

  // Decided = known from the stored state (not open any more), or from this bubble's own answer (done, or 409).
  const target = msg.buttons[0]?.id.split(":")[1];
  const decided =
    (open != null && target != null && !open.has(target)) || !!result?.ok || result?.status === 409;

  async function tap(id: string) {
    setBusy(true);
    setArmed(null);
    try {
      setResult(await pressButton(id)); // one call, no retry
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="step-in max-w-[85%] self-start">
      <div className="rounded-lg rounded-tl-none bg-white px-3 py-2 text-base shadow-sm whitespace-pre-wrap">{msg.body}</div>
      {msg.buttons.length > 0 && (
        <div className="mt-1 flex flex-col gap-1">
          {msg.buttons.map((b) =>
            armed === b.id && !decided ? (
              <div key={b.id} className="flex gap-1">
                <button
                  type="button"
                  disabled={busy}
                  onClick={() => tap(b.id)}
                  className="flex-1 rounded-md bg-emerald-700 px-2 py-1.5 text-sm font-semibold text-white"
                >
                  Tap again: {b.title} ({b.id.split(":")[1]})
                </button>
                <button type="button" onClick={() => setArmed(null)} className="rounded-md bg-white px-2 py-1.5 text-sm shadow-sm">
                  Cancel
                </button>
              </div>
            ) : (
              <button
                key={b.id}
                type="button"
                disabled={busy || decided}
                onClick={() => setArmed(b.id)}
                className="rounded-md bg-white px-2 py-1.5 text-sm font-medium text-sky-700 shadow-sm hover:bg-sky-50 disabled:text-slate-400 disabled:hover:bg-white"
              >
                {b.title}
              </button>
            )
          )}
        </div>
      )}
      {decided && !result && msg.buttons.length > 0 && (
        <p className="mt-1 text-xs text-slate-600">Already decided.</p>
      )}
      {result && <p className={`mt-1 text-xs ${result.ok ? "text-emerald-800" : "text-red-700"}`}>{result.text}</p>}
    </div>
  );
}
