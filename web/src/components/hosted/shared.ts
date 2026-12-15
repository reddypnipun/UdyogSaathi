// Small shared helpers for the hosted screens. No business rules live here: only error wording and the
// same-origin workspace request wrapper used by every hosted tab.
import { ApiError } from "@/lib/api-error";
import { retryMessage } from "@/lib/hosted/onboarding";
import { hostedClient as client } from "@/lib/hosted/runtime";
import type { Audit } from "@/lib/hosted/types";

export const errorText = (error: unknown): string =>
  error instanceof ApiError
    ? `${error.message} (${error.status})`
    : error instanceof Error
      ? error.message
      : String(error);

export const problemText = (error: unknown): string => {
  const text =
    error instanceof ApiError ? error.message : error instanceof Error ? error.message : String(error);
  const wait = error instanceof ApiError ? retryMessage(error.retryAfter) : null;
  return wait ? `${text} ${wait}` : text;
};

export const scoped = <T,>(method: string, path: string, body?: unknown) =>
  client.request<T>(method, path, body, { workspace: true, timeoutMs: 15000 });

export const auditDetail = (detail: Audit["detail"]): string =>
  Object.entries(detail ?? {})
    .map(([key, value]) => `${key}: ${String(value)}`)
    .join(", ");
