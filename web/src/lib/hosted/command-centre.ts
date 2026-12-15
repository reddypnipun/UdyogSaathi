// Pure display rules and example prompts for the hosted agent command centre. Every example maps to a workflow the
// hosted agent's reviewed tools can actually run; voice transcription and live market-price lookup are not offered.
import type { JobState } from "./types";

export type StatusTone = "neutral" | "info" | "good" | "warn" | "bad";

export interface JobStateView {
  label: string;
  tone: StatusTone;
  detail: string;
}

export const JOB_STATE_VIEW: Record<JobState, JobStateView> = {
  queued: {
    label: "Queued",
    tone: "neutral",
    detail: "Waiting for a worker. You can cancel before it starts.",
  },
  running: {
    label: "Running",
    tone: "info",
    detail: "The agent is working through its tools. This page checks for status updates while the job runs.",
  },
  succeeded: {
    label: "Completed",
    tone: "good",
    detail: "The job finished. Read the stored agent response and trace below.",
  },
  failed: {
    label: "Failed",
    tone: "bad",
    detail: "The job did not finish. Read the stored error before starting a new job.",
  },
  cancelled: {
    label: "Cancelled",
    tone: "neutral",
    detail: "This job was cancelled. Nothing else will run for it.",
  },
  interrupted: {
    label: "Interrupted",
    tone: "warn",
    detail: "The job stopped before finishing and is not replayed automatically. Review the record before starting a new job.",
  },
};

export function isTerminalJob(state: JobState): boolean {
  return state === "succeeded" || state === "failed" || state === "cancelled" || state === "interrupted";
}

export interface ExamplePrompt {
  id: string;
  workflow: string;
  title: string;
  description: string;
  prompt: string;
}

export const EXAMPLE_PROMPTS: readonly ExamplePrompt[] = [
  {
    id: "rate-book",
    workflow: "Rate book",
    title: "Check filed rates",
    description: "Looks up rates already in the rate book and reports confirmation, staleness and gaps. It never confirms a rate for you.",
    prompt:
      "Check the rate book for TMT 12mm and tell me which supplier rates are confirmed, which are stale or awaiting my confirmation, and what is missing. Do not confirm anything yourself.",
  },
  {
    id: "supplier-rate",
    workflow: "Supplier rate",
    title: "Save a supplier quotation",
    description: "Reads a supplier message and saves a draft quotation for your confirmation. Edit the example details to match the real message before sending.",
    prompt:
      "Read this supplier rate, stage it for my confirmation, and tell me what is missing: \"Sharma Steel: TMT 12mm, Rs 58/kg ex-works, GST 18% extra, valid until 20 Dec.\"",
  },
  {
    id: "buyer-enquiry",
    workflow: "Buyer enquiry",
    title: "Cost a buyer enquiry",
    description: "Reads the enquiry, creates it only when product, quantity and place are known, then costs it with the engine.",
    prompt:
      "Read this buyer enquiry. If product, quantity and place are all present, create it and cost it. Tell me the light at the buyer's price, the suggested price and the main reason: \"Pune Auto needs 200 MS brackets delivered to Pune by Friday. Seller pays freight. Buyer's price is Rs 126.73 per piece.\"",
  },
  {
    id: "quote-draft",
    workflow: "Quote draft",
    title: "Prepare a quote for approval",
    description: "Costs the open enquiry if needed, tells you the numbers, then drafts a quote for your approval. Nothing is sent to the buyer.",
    prompt:
      "Draft a quote for the open enquiry at the engine's suggested price and leave it for my approval. Do not send anything to the buyer.",
  },
  {
    id: "rate-request",
    workflow: "Rate request",
    title: "Prepare supplier rate requests",
    description: "Prepares an approval request asking suppliers for fresh rates. The app sends nothing; you decide in Approvals.",
    prompt:
      "Prepare WhatsApp rate requests for our TMT suppliers for 2 tonne of TMT 12mm. Leave them for my approval; do not send anything yet.",
  },
  {
    id: "party-note",
    workflow: "Supplier note",
    title: "Save a useful party note",
    description: "Stores one durable fact about a contact for later context. Never save phone numbers or personal details.",
    prompt: "Remember with Sharma Steel: quotes GST extra unless asked. Do not save any phone numbers.",
  },
];
