// Pure rules for the hosted sign-in / registration screen and its URL state. Kept apart from the React component so
// every number and message can be unit-tested without a DOM, and so the screen never grows a second, different rule.
// The password minimum is the API's (api/auth.py PASSWORD_MIN): eight code points, no composition rules.

export const PASSWORD_MIN = 8;
export const PASSWORD_MAX = 128;
export const USERNAME_MIN = 3;
export const USERNAME_MAX = 32;

const USERNAME = /^[a-z0-9._-]{3,32}$/;

export type Tab = "activity" | "rates" | "enquiries" | "contacts" | "approvals" | "settings";
export type Role = "owner" | "member";
export type RegistrationKind = "business" | "trial";

/** The API lowercases ASCII usernames; the screen shows what will be submitted. */
export function normalizeUsername(raw: string): string {
  return raw.trim().toLowerCase();
}

/** The same rule the API applies (3-32 ASCII letters, digits, dot, underscore, hyphen). */
export function usernameProblem(raw: string): string | null {
  const value = normalizeUsername(raw);
  if (!value) return "Enter a username.";
  if (value.length < USERNAME_MIN || value.length > USERNAME_MAX) {
    return `Use ${USERNAME_MIN}–${USERNAME_MAX} characters.`;
  }
  if (!USERNAME.test(value)) return "Use only letters (a–z), digits, dot, underscore or hyphen.";
  return null;
}

/** Length in code points, like the API (not UTF-16 units). */
export function passwordLength(raw: string): number {
  return Array.from(raw).length;
}

/**
 * The API's rule for a NEW password. Signing in only checks that a password was entered: the API verifies the stored
 * credential and never re-applies today's minimum, so an older account still works.
 */
export function passwordProblem(raw: string, options: { required?: boolean } = {}): string | null {
  if (!raw) return options.required === false ? null : "Enter a password.";
  const length = passwordLength(raw);
  if (length < PASSWORD_MIN) return `Use at least ${PASSWORD_MIN} characters.`;
  if (length > PASSWORD_MAX) return `Use at most ${PASSWORD_MAX} characters.`;
  return null;
}

/** Signing in: a password must be entered, but today's minimum is never applied (older accounts still work). */
export function loginPasswordProblem(raw: string): string | null {
  return raw ? null : "Enter a password.";
}

export function passwordHint(): string {
  return `At least ${PASSWORD_MIN} characters. Any characters, spaces and emoji are fine.`;
}

/** Only the sections the role may use. A member never sees owner-only tabs in the URL either. */
export function tabsFor(role: Role): Tab[] {
  return role === "owner" ? ["activity", "rates", "enquiries", "contacts", "approvals", "settings"] : ["activity", "rates", "enquiries"];
}

/** The tab named by `?tab=`, but only if this role may open it; anything else falls back to activity. */
export function tabFromSearch(search: string, role: Role): Tab {
  const value = new URLSearchParams(search).get("tab") ?? "";
  return (tabsFor(role) as string[]).includes(value) ? (value as Tab) : "activity";
}

/** The query string for a tab, preserving unrelated parameters (e.g. ?run= from another screen). */
export function searchForTab(tab: Tab, search: string): string {
  const params = new URLSearchParams(search);
  if (tab === "activity") params.delete("tab");
  else params.set("tab", tab);
  const query = params.toString();
  return query ? `?${query}` : "";
}

/** Which onboarding form a submission uses, or null when registration is not offered at all. */
export function registrationKind(kinds: readonly string[], tryTrial: boolean): RegistrationKind | null {
  const trial = kinds.includes("trial");
  const business = kinds.includes("business");
  if (trial && (tryTrial || !business)) return "trial";
  if (business) return "business";
  return null;
}

export function offersTrial(kinds: readonly string[]): boolean {
  return kinds.includes("trial");
}

/** A 429 is temporary: turn the API's Retry-After seconds into a sentence a person can act on. */
export function retryMessage(retryAfter: number | null | undefined): string | null {
  if (typeof retryAfter !== "number" || !Number.isFinite(retryAfter) || retryAfter <= 0) return null;
  const seconds = Math.ceil(retryAfter);
  if (seconds < 60) return `Try again in ${seconds} second${seconds === 1 ? "" : "s"}.`;
  const minutes = Math.ceil(seconds / 60);
  if (minutes < 60) return `Try again in about ${minutes} minute${minutes === 1 ? "" : "s"}.`;
  const hours = Math.ceil(minutes / 60);
  return `Try again in about ${hours} hour${hours === 1 ? "" : "s"}.`;
}
