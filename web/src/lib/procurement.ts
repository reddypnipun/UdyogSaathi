// Display-only procurement rules. No money, weight, margin or landed-cost maths happens here: values are read
// straight from the API / engine response (or the mock fixture) and only classified for presentation.
import type { Basis, RateRow } from "./types";

export type RateStatus = "rejected" | "confirmed" | "awaiting" | "stale";

/** Rejected wins over everything; a stale confirmed rate is still marked stale, never silently used. */
export function rateStatus(r: RateRow): RateStatus {
  if (r.rejected_by_owner) return "rejected";
  if (r.stale) return "stale";
  return r.confirmed_by_owner ? "confirmed" : "awaiting";
}

const BASIS_WORDS: Record<Basis, string> = {
  delivered: "Delivered",
  ex_works: "Ex-works",
};

export function basisLabel(basis: string): string {
  return BASIS_WORDS[basis as Basis] ?? basis;
}
