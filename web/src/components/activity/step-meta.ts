import {
  AlertTriangle,
  Check,
  Flag,
  Hand,
  ShieldX,
  Sparkles,
  Wrench,
  type LucideIcon,
} from "lucide-react";
import type { AgentStep, RunStatus } from "@/lib/types";

// Plain-language names for tools (plan Y1.3).
export const TOOL_LABELS: Record<string, string> = {
  transcribe_voice: "Listened to voice note",
  extract_quote: "Read the rate",
  extract_enquiry: "Read the enquiry",
  stage_rate: "Filed in rate book",
  lookup_rates: "Looked up rates",
  get_party_profile: "Checked who this is",
  remember_note: "Made a note",
  create_enquiry: "Opened an enquiry",
  cost_enquiry: "Costed the order",
  price_check: "Checked a price",
  market_price: "Checked market price",
  draft_quote: "Drafted a quote",
  request_rates: "Asked for rates",
  notify_owner: "Messaged the owner",
};

export function toolLabel(name: string | null): string {
  if (!name) return "Tool";
  return TOOL_LABELS[name] ?? name;
}

export interface StepMeta {
  icon: LucideIcon;
  title: string;
  tone: "neutral" | "good" | "block" | "wait" | "final" | "error";
}

export function stepMeta(s: AgentStep): StepMeta {
  switch (s.type) {
    case "llm":
      return { icon: Sparkles, title: "Agent thinks", tone: "neutral" };
    case "tool_call":
      return { icon: Wrench, title: toolLabel(s.name), tone: "neutral" };
    case "tool_result":
      return { icon: Check, title: `${toolLabel(s.name)}: done`, tone: "good" };
    case "guardrail_block":
      return { icon: ShieldX, title: `Blocked by ${s.name ?? "guardrail"}`, tone: "block" };
    case "approval_requested":
      return { icon: Hand, title: "Waiting for owner", tone: "wait" };
    case "final":
      return { icon: Flag, title: "Finished", tone: "final" };
    case "error":
    default:
      return { icon: AlertTriangle, title: "Error", tone: "error" };
  }
}

export const TONE_CLASSES: Record<StepMeta["tone"], { dot: string; card: string }> = {
  neutral: { dot: "bg-slate-100 text-slate-700 border-slate-300", card: "bg-card" },
  good: { dot: "bg-emerald-100 text-emerald-700 border-emerald-300", card: "bg-card" },
  block: { dot: "bg-red-600 text-white border-red-700", card: "bg-red-50 border-red-400 border-2" },
  wait: { dot: "bg-amber-100 text-amber-800 border-amber-400", card: "bg-amber-50 border-amber-300" },
  final: { dot: "bg-slate-900 text-white border-slate-900", card: "bg-card" },
  error: { dot: "bg-red-100 text-red-700 border-red-300", card: "bg-red-50 border-red-300" },
};

export const RUN_STATUS: Record<RunStatus, { label: string; className: string }> = {
  running: { label: "Working", className: "bg-sky-100 text-sky-800 border-sky-300" },
  done: { label: "Done", className: "bg-emerald-100 text-emerald-800 border-emerald-300" },
  waiting_approval: { label: "Waiting for approval", className: "bg-amber-100 text-amber-900 border-amber-300" },
  blocked: { label: "Blocked", className: "bg-red-100 text-red-800 border-red-300" },
  error: { label: "Error", className: "bg-red-100 text-red-800 border-red-300" },
  budget_exceeded: { label: "Stopped (budget)", className: "bg-red-100 text-red-800 border-red-300" },
};
