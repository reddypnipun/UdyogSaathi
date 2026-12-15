"use client";
// Sign-in for the hosted backup (Supabase Auth, free tier). Login, registration, password reset and the
// "Try a demo" account all go to Supabase straight from the browser; the API only sees the access token
// (Authorization: Bearer <token>) and answers GET /me with the user's workspace.
// No NEXT_PUBLIC_SUPABASE_URL / NEXT_PUBLIC_SUPABASE_ANON_KEY = auth is off and the app behaves as before (no login).
import { createContext, useCallback, useContext, useEffect, useMemo, useState } from "react";
import { createClient, type Session, type SupabaseClient } from "@supabase/supabase-js";
import { USE_MOCKS, api, setAuthHooks } from "./api";

const SUPABASE_URL = process.env.NEXT_PUBLIC_SUPABASE_URL || "";
const SUPABASE_ANON_KEY = process.env.NEXT_PUBLIC_SUPABASE_ANON_KEY || "";
export const AUTH_ENABLED = !!SUPABASE_URL && !!SUPABASE_ANON_KEY;

let client: SupabaseClient | null = null;
function supabase(): SupabaseClient {
  if (!AUTH_ENABLED) throw new Error("Sign-in is not configured on this site.");
  client ??= createClient(SUPABASE_URL, SUPABASE_ANON_KEY, {
    auth: { persistSession: true, autoRefreshToken: true, detectSessionInUrl: true },
  });
  return client;
}

/** GET /me (Nipun's backend). Optional: while the route is missing, the app falls back to the token's own data. */
export interface Me {
  user_id: string;
  email: string | null;
  is_trial: boolean;
  workspace_id: string;
  business_name: string | null;
}

type AuthState = {
  enabled: boolean;
  ready: boolean; // the stored session has been read
  session: Session | null;
  me: Me | null;
  signIn: (email: string, password: string) => Promise<void>;
  register: (email: string, password: string, businessName: string) => Promise<{ needsConfirm: boolean }>;
  startTrial: () => Promise<void>;
  sendReset: (email: string) => Promise<void>;
  setNewPassword: (password: string) => Promise<void>;
  signOut: () => Promise<void>;
};

const AuthContext = createContext<AuthState | null>(null);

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

export function AuthProvider({ children }: { children: React.ReactNode }) {
  const [ready, setReady] = useState(!AUTH_ENABLED);
  const [session, setSession] = useState<Session | null>(null);
  const [meFor, setMeFor] = useState<{ userId: string; me: Me } | null>(null);

  useEffect(() => {
    if (!AUTH_ENABLED) return;
    const sb = supabase();
    sb.auth.getSession().then(({ data }) => {
      setSession(data.session);
      setReady(true);
    });
    const { data } = sb.auth.onAuthStateChange((_event, s) => setSession(s));
    return () => data.subscription.unsubscribe();
  }, []);

  // Every API call carries the current token; a 401 means it is gone or expired: sign out (the shell shows Login).
  useEffect(() => {
    if (!AUTH_ENABLED) return;
    setAuthHooks({
      token: async () => (await supabase().auth.getSession()).data.session?.access_token ?? null,
      unauthorized: () => void supabase().auth.signOut(),
    });
  }, []);

  const userId = session?.user.id ?? null;
  useEffect(() => {
    if (!AUTH_ENABLED || !userId || USE_MOCKS) return;
    let live = true;
    api
      .get<Me>("/me")
      .then((m) => live && setMeFor({ userId, me: m }))
      .catch(() => {}); // older API without /me: fall back to the token (useWorkspace)
    return () => {
      live = false;
    };
  }, [userId]);

  const signIn = useCallback(async (email: string, password: string) => {
    const { error } = await supabase().auth.signInWithPassword({ email, password });
    if (error) throw error;
  }, []);

  const register = useCallback(async (email: string, password: string, businessName: string) => {
    const { data, error } = await supabase().auth.signUp({
      email,
      password,
      options: { data: { business_name: businessName }, emailRedirectTo: `${window.location.origin}/` },
    });
    if (error) throw error;
    return { needsConfirm: !data.session };
  }, []);

  const startTrial = useCallback(async () => {
    const { error } = await supabase().auth.signInAnonymously({ options: { data: { business_name: "Demo Fabricators (trial)" } } });
    if (error) throw error;
  }, []);

  const sendReset = useCallback(async (email: string) => {
    const { error } = await supabase().auth.resetPasswordForEmail(email, { redirectTo: `${window.location.origin}/reset-password` });
    if (error) throw error;
  }, []);

  const setNewPassword = useCallback(async (password: string) => {
    const { error } = await supabase().auth.updateUser({ password });
    if (error) throw error;
  }, []);

  const signOut = useCallback(async () => {
    if (AUTH_ENABLED) await supabase().auth.signOut();
  }, []);

  const me = meFor && meFor.userId === userId ? meFor.me : null;
  const value = useMemo<AuthState>(
    () => ({ enabled: AUTH_ENABLED, ready, session, me, signIn, register, startTrial, sendReset, setNewPassword, signOut }),
    [ready, session, me, signIn, register, startTrial, sendReset, setNewPassword, signOut]
  );
  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

export function useAuth(): AuthState {
  const ctx = useContext(AuthContext);
  if (!ctx) throw new Error("useAuth outside AuthProvider");
  return ctx;
}

/** What the header shows: the business name and whether this is the fictional demo account. */
export function useWorkspace(): { businessName: string; email: string | null; isTrial: boolean } {
  const { enabled, session, me } = useAuth();
  if (!enabled) return { businessName: process.env.NEXT_PUBLIC_UNIT_NAME || "Shree Ganesh Fabricators", email: null, isTrial: false };
  const meta = (session?.user.user_metadata ?? {}) as { business_name?: string };
  const isTrial = me?.is_trial ?? !!session?.user.is_anonymous;
  return {
    businessName: me?.business_name || meta.business_name || (isTrial ? "Demo Fabricators (trial)" : "My business"),
    email: me?.email ?? session?.user.email ?? null,
    isTrial,
  };
}
