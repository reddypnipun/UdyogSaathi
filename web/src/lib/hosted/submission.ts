// Submission-key safety for the hosted composer and WhatsApp import panel.
//
// The server binds an idempotency key to the exact first request it saw for that key (workspace, sender,
// message, channel). Reusing the key with ANY changed field is a 409 ("that idempotency key was used for a
// different request") and the original submission may already have been admitted. So the client binds the key
// to a digest of the exact payload it first sent with:
//   - identical retry              -> reuse the same key (safe, server returns the same job)
//   - any field changed            -> NEVER submit with the old key; the user starts a new submission
//   - digest unknown (restored from an older build's storage, or serde without one)
//                                    -> outcome uncertain: block, tell the user to check Activity History,
//                                       offer an explicit fresh start
// The digest is a plain FNV-1a hash used only to detect "did the fields change?" in this browser. It is not
// a security boundary (the server's own digest is) and the message text itself is never stored.

export interface BoundSubmission {
  key: string;
  /** Digest of the exact payload first submitted with this key, or null when unknown (legacy restore). */
  digest: string | null;
}

export type SubmissionDecision =
  | { action: "fresh"; key: string; digest: string }
  | { action: "reuse"; key: string; digest: string }
  | { action: "conflict" }
  | { action: "uncertain" };

/** Deterministic digest over the exact payload parts (workspace + sender + channel + exact text). */
export function payloadDigest(parts: readonly string[]): string {
  let h1 = 0x811c9dc5;
  let h2 = 0x01000193 ^ 0x9e3779b9;
  const text = parts.join("\u0000");
  for (let i = 0; i < text.length; i++) {
    const c = text.charCodeAt(i);
    h1 = Math.imul(h1 ^ c, 0x01000193) >>> 0;
    h2 = Math.imul(h2 ^ (c + i), 0x85ebca6b) >>> 0;
  }
  return `${h1.toString(16).padStart(8, "0")}${h2.toString(16).padStart(8, "0")}`;
}

/**
 * Decide a submit attempt. `previous` is the bound submission held in state/storage (null = none yet).
 * `previousDigest` is the digest of the payload being submitted now.
 */
export function decideSubmission(
  previous: BoundSubmission | null,
  previousDigest: string,
  makeKey: () => string
): SubmissionDecision {
  if (!previous) return { action: "fresh", key: makeKey(), digest: previousDigest };
  if (previous.digest === null) return { action: "uncertain" };
  if (previous.digest !== previousDigest) return { action: "conflict" };
  return { action: "reuse", key: previous.key, digest: previousDigest };
}

/** A 409 from the server means this key is bound to a different request server-side: it is burned for any
 *  other payload. The only safe recovery is an explicit fresh start (new key on next submit). */
export function isConflictStatus(error: unknown): boolean {
  return typeof error === "object" && error !== null && (error as { status?: unknown }).status === 409;
}
