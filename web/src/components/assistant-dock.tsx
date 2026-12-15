"use client";
// The AI assistant, one tap away on every page: a floating button opens a side panel with the agent's messages to
// the owner and a box to talk to it. What the box does depends on the server's mode (GET /capabilities):
// - owner instructions open (Assisted WhatsApp): the same form as Import & instruct (POST /owner/instruction);
// - simulation open: a message from the owner's number (POST /simulate/message), like the owner writing on WhatsApp;
// - otherwise: no input, only the notes and a pointer to Agent activity.
// Anything for a supplier or buyer still waits on Approvals: the assistant never sends on its own.
import { useEffect, useState } from "react";
import Link from "next/link";
import { Bot, Loader2, Send, Sparkles, X } from "lucide-react";
import { MessageForm } from "@/components/assisted/message-form";
import { OwnerChatPanel } from "@/components/owner-chat-panel";
import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/textarea";
import { useCapabilities } from "@/lib/capabilities";
import { OWNER_PHONE, sendMessage } from "@/lib/simulate";
import { cn } from "@/lib/utils";

const IDEAS = [
  "Aaj MS angle ka sabse sasta rate kiska hai?",
  "Sharma aur Gupta se aaj ka rate mangwao",
  "Pune Auto ke enquiry ka quote 128 rupaye pe banao",
];

export function AssistantDock() {
  const [open, setOpen] = useState(false);

  useEffect(() => {
    function onKey(e: KeyboardEvent) {
      if (e.key === "Escape") setOpen(false);
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        setOpen((o) => !o);
      }
    }
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  return (
    <>
      {!open && <Fab onClick={() => setOpen(true)} />}
      {open && (
        <div className="fixed inset-0 z-40 bg-slate-950/30 lg:bg-transparent lg:pointer-events-none" onClick={() => setOpen(false)} />
      )}
      <aside
        role="dialog"
        aria-label="UdyogSaathi assistant"
        aria-hidden={!open}
        className={cn(
          "fixed inset-y-0 right-0 z-50 flex w-full max-w-md flex-col border-l bg-background shadow-2xl transition-transform duration-200",
          open ? "translate-x-0" : "pointer-events-none translate-x-full"
        )}
      >
        <header className="flex items-center gap-3 bg-sidebar px-4 py-3 text-white">
          <span className="grid size-9 place-items-center rounded-full bg-brand text-brand-foreground">
            <Bot className="size-5" />
          </span>
          <div className="min-w-0 flex-1 leading-tight">
            <div className="font-semibold">Ask UdyogSaathi</div>
            <div className="text-xs text-sidebar-muted">Nothing goes to a supplier or buyer without your approval</div>
          </div>
          <button type="button" aria-label="Close assistant" onClick={() => setOpen(false)} className="rounded p-1.5 hover:bg-white/10">
            <X className="size-5" />
          </button>
        </header>
        {open && <AssistantBody />}
      </aside>
    </>
  );
}

function Fab({ onClick }: { onClick: () => void }) {
  return (
    <button
      type="button"
      onClick={onClick}
      title="Ask the assistant (Ctrl+K)"
      className="fixed bottom-5 right-5 z-40 flex items-center gap-2 rounded-full bg-primary py-3 pl-4 pr-5 font-semibold text-primary-foreground shadow-lg ring-4 ring-brand/30 transition hover:-translate-y-0.5 hover:shadow-xl"
    >
      <Sparkles className="size-5 text-brand" />
      <span className="hidden sm:inline">Ask assistant</span>
    </button>
  );
}

function AssistantBody() {
  const { caps } = useCapabilities();
  return (
    <div className="flex min-h-0 flex-1 flex-col gap-3 overflow-y-auto p-4">
      <OwnerChatPanel />
      {caps?.owner_instructions ? (
        <MessageForm kind="instruction" enabled />
      ) : caps?.simulation && OWNER_PHONE ? (
        <OwnerMessageBox />
      ) : (
        <p className="rounded-lg border border-dashed px-3 py-3 text-sm text-muted-foreground">
          {caps
            ? "Talking to the agent from here is not open on this server. Its messages come to your WhatsApp."
            : "Connecting to the server..."}{" "}
          See every step on{" "}
          <Link href="/activity" className="font-medium underline">
            Agent activity
          </Link>
          .
        </p>
      )}
    </div>
  );
}

// Simulation: the owner writes to the agent as on WhatsApp. One call per press; the result shows in the feed above.
function OwnerMessageBox() {
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState<{ ok: boolean; text: string } | null>(null);

  async function send(body: string) {
    if (!body.trim()) return;
    setBusy(true);
    setNote(null);
    try {
      const res = await sendMessage({ from_phone: OWNER_PHONE, text: body });
      setText("");
      setNote({ ok: true, text: `Sent. The agent is working on it (run ${res.run_id}); its reply appears above.` });
    } catch (e) {
      setNote({ ok: false, text: `Not sent: ${e instanceof Error ? e.message : String(e)}` });
    } finally {
      setBusy(false);
    }
  }

  return (
    <form
      className="sticky bottom-0 flex flex-col gap-2 rounded-xl border bg-card p-3 shadow-sm"
      onSubmit={(e) => {
        e.preventDefault();
        void send(text);
      }}
    >
      <div className="flex flex-wrap gap-1.5">
        {IDEAS.map((i) => (
          <button key={i} type="button" disabled={busy} onClick={() => setText(i)} className="rounded-full border bg-muted px-2.5 py-1 text-xs hover:bg-accent">
            {i}
          </button>
        ))}
      </div>
      <Textarea
        aria-label="Message to the agent"
        placeholder="Type in Hindi, English or Hinglish"
        value={text}
        onChange={(e) => setText(e.target.value)}
        onKeyDown={(e) => {
          if (e.key === "Enter" && !e.shiftKey) {
            e.preventDefault();
            void send(text);
          }
        }}
        className="min-h-16 text-base"
      />
      <div className="flex items-center gap-2">
        {note && <p className={cn("flex-1 text-xs", note.ok ? "text-emerald-800" : "text-red-700")}>{note.text}</p>}
        <Button type="submit" disabled={busy || !text.trim()} className="ml-auto">
          {busy ? <Loader2 className="animate-spin" /> : <Send />} Send
        </Button>
      </div>
    </form>
  );
}
