// Session storage contains only opaque server identifiers. No request text, CSRF or credential is persisted.
export type Recovery = { key: string; jobId: string | null; digest?: string | null };
type Store = Pick<Storage, "getItem" | "setItem" | "removeItem" | "key" | "length">;
const PREFIX = "udyog:hosted-job:v1:";
const ID = /^[A-Za-z0-9_-]{8,64}$/;
const JOB = /^[A-Za-z0-9_-]{1,128}$/;
export const recoverySlot = (userId: string, workspaceId: string) => `${PREFIX}${encodeURIComponent(userId)}:${encodeURIComponent(workspaceId)}`;
export function readRecovery(store: Store, userId: string, workspaceId: string): Recovery | null {
  try {
    const raw = store.getItem(recoverySlot(userId, workspaceId));
    if (!raw) return null;
    const value = JSON.parse(raw) as Recovery;
    if (!(typeof value.key === "string" && ID.test(value.key) && (value.jobId === null || typeof value.jobId === "string" && JOB.test(value.jobId)))) return null;
    // Optional payload digest (submission.ts): binds the key to the exact request. Absent in older slots.
    const digest = typeof value.digest === "string" && /^[0-9a-f]{16}$/.test(value.digest) ? value.digest : undefined;
    return digest === undefined ? { key: value.key, jobId: value.jobId } : { key: value.key, jobId: value.jobId, digest };
  } catch { return null; }
}
export function saveRecovery(store: Store, userId: string, workspaceId: string, value: Recovery) {
  if (!ID.test(value.key) || value.jobId !== null && !JOB.test(value.jobId)) throw new Error("Invalid recovery identifier");
  if (value.digest !== undefined && value.digest !== null && !/^[0-9a-f]{16}$/.test(value.digest)) throw new Error("Invalid recovery digest");
  store.setItem(recoverySlot(userId, workspaceId), JSON.stringify(value));
}
export function clearRecovery(store: Store, userId: string, workspaceId: string) { store.removeItem(recoverySlot(userId, workspaceId)); }
export function clearUserRecovery(store: Store, userId: string) {
  const prefix = `${PREFIX}${encodeURIComponent(userId)}:`;
  for (let i = store.length - 1; i >= 0; i--) { const key = store.key(i); if (key?.startsWith(prefix)) store.removeItem(key); }
}
