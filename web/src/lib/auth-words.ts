// Pure helpers for the sign-in pages (no imports: this file also runs under `node --test`).

// Supabase's English errors, in plain words for a factory owner.
export function authErrorWords(e: unknown): string {
  const msg = e instanceof Error ? e.message : String(e);
  if (/invalid login credentials/i.test(msg)) return "Email or password is wrong. Try again, or reset your password.";
  if (/email not confirmed/i.test(msg)) return "Please confirm your email first: open the link we sent you.";
  if (/already registered|already exists/i.test(msg)) return "This email already has an account. Log in instead.";
  if (/anonymous sign-ins are disabled/i.test(msg)) return "The demo account is switched off on this site right now.";
  if (/password should be at least/i.test(msg)) return "Use a password of at least 8 characters.";
  if (/rate limit|too many/i.test(msg)) return "Too many tries. Wait a minute and try again.";
  if (/fetch|network/i.test(msg)) return "Cannot reach the sign-in service. Check your internet and try again.";
  return msg;
}

/** Where to go after logging in: only a path inside this app, never another site ("//evil.com", "https://..."). */
export function safeNext(raw: string | null): string {
  return raw && raw.startsWith("/") && !raw.startsWith("//") && !raw.startsWith("/\\") ? raw : "/";
}
