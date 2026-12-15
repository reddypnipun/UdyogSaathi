"use client";
import { useEffect, useState } from "react";
import {
  BookOpen,
  Calculator,
  Eye,
  EyeOff,
  Info,
  Loader2,
  ShieldCheck,
  Sparkles,
  TriangleAlert,
} from "lucide-react";
import { hostedClient as client } from "@/lib/hosted/runtime";
import {
  PASSWORD_MAX,
  PASSWORD_MIN,
  USERNAME_MAX,
  loginPasswordProblem,
  normalizeUsername,
  offersTrial,
  passwordHint,
  passwordProblem,
  registrationKind,
  usernameProblem,
  type RegistrationKind,
} from "@/lib/hosted/onboarding";
import type { Registration } from "@/lib/hosted/types";
import { HostedAvailabilityNotice } from "./availability";
import { BrandLockup } from "./logo";
import { problemText } from "./shared";

export function AuthScreen({ onLogin }: { onLogin: () => void }) {
  const [mode, setMode] = useState<"login" | "register">("login");
  const [registration, setRegistration] = useState<Registration | null>(null);
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [showPassword, setShowPassword] = useState(false);
  const [tried, setTried] = useState(false);
  const [tryTrial, setTryTrial] = useState(false);
  const [unit, setUnit] = useState("");
  const [city, setCity] = useState("");
  const [gstin, setGstin] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  useEffect(() => {
    client
      .request<Registration>("GET", "/auth/registration")
      .then(setRegistration)
      .catch((e) => setNotice(problemText(e)));
  }, []);

  const kinds = registration?.kinds ?? [];
  const canRegister = registration?.enabled === true && kinds.length > 0;
  const trialOffered = offersTrial(kinds);
  const kind = registrationKind(kinds, tryTrial);
  const usernameIssue = tried ? usernameProblem(username) : null;
  const passwordProblemForMode = (value: string) =>
    mode === "login" ? loginPasswordProblem(value) : passwordProblem(value);
  const passwordIssue = tried ? passwordProblemForMode(password) : null;
  const unitIssue = tried && mode === "register" && kind === "business" && !unit.trim() ? "Enter the unit name." : null;

  const switchMode = (next: "login" | "register") => {
    setMode(next);
    setTried(false);
    setError("");
    setNotice("");
  };

  const startTrial = () => {
    setTryTrial(true);
    switchMode("register");
  };

  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    setTried(true);
    setError("");
    setNotice("");
    const name = normalizeUsername(username);
    const first =
      usernameProblem(username) ??
      passwordProblemForMode(password) ??
      (mode === "register" && kind === null ? "Registration is not open right now." : null) ??
      (mode === "register" && kind === "business" && !unit.trim() ? "Enter the unit name." : null);
    if (first) {
      setError(first);
      return;
    }
    setBusy(true);
    try {
      if (mode === "login") {
        await client.login(name, password);
        setPassword("");
        onLogin();
        return;
      }
      const body =
        kind === "business"
          ? {
              kind,
              username: name,
              password,
              business: {
                unit_name: unit.trim(),
                ...(city.trim() ? { city: city.trim() } : {}),
                ...(gstin.trim() ? { gstin: gstin.trim().toUpperCase() } : {}),
              },
            }
          : { kind: "trial", username: name, password };
      await client.request("POST", "/auth/register", body);
      // The account was just created with exactly these credentials, so sign in here instead of asking for them
      // again (a second manual sign-in is only another chance to mistype or hit a cooldown). On failure the form
      // falls back to a normal sign-in with the same values still filled in.
      try {
        await client.login(name, password);
        setPassword("");
        onLogin();
      } catch {
        switchMode("login");
        setNotice("Your workspace was created. Sign in with the same username and password.");
      }
    } catch (err) {
      setError(problemText(err));
    } finally {
      setBusy(false);
    }
  };

  const title = mode === "login" ? "Log in" : kind === "trial" ? "Start a trial workspace" : "Register your fabrication unit";
  const subtitle =
    mode === "login"
      ? "Sign in to your hosted workspace."
      : "One account owns the workspace it creates. All data stays inside it.";

  return (
    <div className="hosted-auth">
      <div className="h-auth-shell">
        <aside className="h-auth-story" aria-label="About UdyogSaathi">
          <div>
            <div className="flex items-center gap-2.5 text-[var(--h-paper)]">
              <BrandLockup />
            </div>
            <div className="mt-8 max-w-xl sm:mt-12 lg:mt-16">
              <p className="h-mono text-[0.68rem] uppercase tracking-[0.16em] text-[#d9b06d]">
                Deal desk for steel fabrication units
              </p>
              <h1 className="mt-3 text-[clamp(1.85rem,4.2vw,3.5rem)] font-bold leading-[1.04] tracking-[-0.035em] text-[var(--h-paper)]">
                AI reads. Code calculates. You decide.
              </h1>
              <p className="mt-4 max-w-lg text-[0.96rem] leading-relaxed text-[rgba(247,244,236,0.76)]">
                Turn supplier rates and buyer enquiries into clear numbers, with every outbound message still under your control.
              </p>
            </div>
          </div>

          <div className="h-auth-story-extra">
            <div className="h-auth-loop" aria-label="How the desk works">
              <div className="h-auth-loop-item">
                <span className="h-mono flex size-8 shrink-0 items-center justify-center rounded-lg border border-[rgba(197,138,50,0.45)] bg-[rgba(197,138,50,0.14)] text-xs font-bold text-[#e2bb7b]">
                  01
                </span>
                <div>
                  <div className="flex items-center gap-2 text-sm font-bold text-[var(--h-paper)]">
                    <BookOpen className="size-4 text-[#d9b06d]" aria-hidden /> Read
                  </div>
                  <p className="mt-0.5 text-sm leading-relaxed text-[rgba(247,244,236,0.7)]">
                    Supplier rates and buyer enquiries become structured drafts. Missing facts stay missing and become questions.
                  </p>
                </div>
              </div>
              <div className="h-auth-loop-item">
                <span className="h-mono flex size-8 shrink-0 items-center justify-center rounded-lg border border-[rgba(197,138,50,0.45)] bg-[rgba(197,138,50,0.14)] text-xs font-bold text-[#e2bb7b]">
                  02
                </span>
                <div>
                  <div className="flex items-center gap-2 text-sm font-bold text-[var(--h-paper)]">
                    <Calculator className="size-4 text-[#d9b06d]" aria-hidden /> Calculate
                  </div>
                  <p className="mt-0.5 text-sm leading-relaxed text-[rgba(247,244,236,0.7)]">
                    Costs, landed rates, margins and pricing lights come from tested engine code, never from the language model.
                  </p>
                </div>
              </div>
              <div className="h-auth-loop-item">
                <span className="h-mono flex size-8 shrink-0 items-center justify-center rounded-lg border border-[rgba(197,138,50,0.45)] bg-[rgba(197,138,50,0.14)] text-xs font-bold text-[#e2bb7b]">
                  03
                </span>
                <div>
                  <div className="flex items-center gap-2 text-sm font-bold text-[var(--h-paper)]">
                    <ShieldCheck className="size-4 text-[#d9b06d]" aria-hidden /> Decide
                  </div>
                  <p className="mt-0.5 text-sm leading-relaxed text-[rgba(247,244,236,0.7)]">
                    Nothing goes to a buyer, supplier or transporter without your approval. The app prepares and records; you send.
                  </p>
                </div>
              </div>
            </div>
          </div>

          <p className="h-auth-story-extra h-mono text-[0.66rem] uppercase tracking-[0.14em] text-[rgba(247,244,236,0.48)]">
            Hosted workspace · Owner-controlled outbound
          </p>
        </aside>

        <main className="h-auth-panel">
          <div className="w-full max-w-[30rem]">
            <section className="h-auth-card h-rise space-y-4" aria-labelledby="auth-title">
              <div className="space-y-1">
                <div className="flex flex-wrap items-center gap-2">
                  <span className="h-kicker">{mode === "login" ? "Welcome back" : "New workspace"}</span>
                  {mode === "register" && trialsLanguage(trialOffered, canRegister) && (
                    <span className="h-badge h-badge-brass">
                      <Sparkles aria-hidden /> Trial available
                    </span>
                  )}
                </div>
                <h2 id="auth-title" className="text-[1.65rem] font-bold leading-tight tracking-[-0.025em] text-[var(--h-navy)]">
                  {title}
                </h2>
                <p className="h-subtitle">{subtitle}</p>
              </div>

              {canRegister && (
                <div role="group" aria-label="Sign in or create an account" className="h-segment-group">
                  <button
                    type="button"
                    className="h-segment"
                    aria-pressed={mode === "login"}
                    onClick={() => switchMode("login")}
                  >
                    Log in
                  </button>
                  <button
                    type="button"
                    className="h-segment"
                    aria-pressed={mode === "register"}
                    onClick={() => switchMode("register")}
                  >
                    Register
                  </button>
                </div>
              )}

              {mode === "register" && trialOffered && (
                <label
                  htmlFor="try-trial"
                  className="flex cursor-pointer items-start gap-3 rounded-xl border border-[#d8b06d] bg-[linear-gradient(135deg,#fbf2df,#f7f4ec)] p-3.5 shadow-[0_8px_24px_-22px_rgba(116,80,15,0.65)] transition-colors hover:border-[#c58a32]"
                >
                  <input
                    id="try-trial"
                    type="checkbox"
                    className="mt-1 size-4 accent-[var(--h-steel)]"
                    checked={kind === "trial"}
                    disabled={!kinds.includes("business")}
                    onChange={(e) => setTryTrial(e.target.checked)}
                  />
                  <span className="min-w-0">
                    <span className="flex flex-wrap items-center gap-2 font-bold text-[var(--h-navy)]">
                      I&apos;m just trying out UdyogSaathi
                      <span className="h-badge h-badge-brass">Fictional data</span>
                    </span>
                    <span className="mt-1 block text-sm leading-relaxed text-[var(--h-ink-soft)]">
                      Creates a real trial workspace pre-filled with clearly fictional suppliers, rates and contacts.
                      Nothing is sent to anyone, and outbound actions stay unavailable.
                    </span>
                  </span>
                </label>
              )}

              {mode === "register" && !registration && !notice && (
                <p role="status" className="h-info-note flex items-center gap-2">
                  <Loader2 className="size-4 animate-spin" aria-hidden /> Checking which sign-up options are open…
                </p>
              )}
              {mode === "register" && canRegister && kind === null && (
                <p role="alert" className="h-alert">
                  Registration is not open right now.
                </p>
              )}

              <form onSubmit={submit} noValidate className="space-y-3.5">
                <div>
                  <label htmlFor="auth-username" className="h-label">
                    Username
                  </label>
                  <input
                    id="auth-username"
                    name="username"
                    className="h-input"
                    value={username}
                    onChange={(e) => setUsername(e.target.value)}
                    required
                    autoComplete="username"
                    autoCapitalize="none"
                    autoCorrect="off"
                    spellCheck={false}
                    maxLength={USERNAME_MAX}
                    aria-invalid={Boolean(usernameIssue)}
                    aria-describedby={usernameIssue ? "auth-username-error" : undefined}
                  />
                  {usernameIssue && (
                    <p id="auth-username-error" className="mt-1 text-sm font-medium text-[var(--h-danger)]">
                      {usernameIssue}
                    </p>
                  )}
                </div>

                <div>
                  <label htmlFor="auth-password" className="h-label">
                    Password
                  </label>
                  <div className="relative">
                    <input
                      id="auth-password"
                      name="password"
                      className="h-input pr-24"
                      type={showPassword ? "text" : "password"}
                      value={password}
                      onChange={(e) => setPassword(e.target.value)}
                      required
                      minLength={mode === "login" ? undefined : PASSWORD_MIN}
                      maxLength={PASSWORD_MAX}
                      autoComplete={mode === "login" ? "current-password" : "new-password"}
                      aria-invalid={Boolean(passwordIssue)}
                      aria-describedby={`auth-password-help${passwordIssue ? " auth-password-error" : ""}`}
                    />
                    <button
                      type="button"
                      className="h-btn h-btn-ghost h-btn-sm absolute right-1.5 top-1/2 -translate-y-1/2"
                      onClick={() => setShowPassword((v) => !v)}
                      aria-pressed={showPassword}
                      aria-controls="auth-password"
                      aria-label={showPassword ? "Hide password" : "Show password"}
                    >
                      {showPassword ? <EyeOff aria-hidden /> : <Eye aria-hidden />}
                      {showPassword ? "Hide" : "Show"}
                    </button>
                  </div>
                  <p id="auth-password-help" className="h-help mt-1">
                    {mode === "login" ? "Enter the password for this account." : passwordHint()}
                  </p>
                  {passwordIssue && (
                    <p id="auth-password-error" className="mt-1 text-sm font-medium text-[var(--h-danger)]">
                      {passwordIssue}
                    </p>
                  )}
                </div>

                {mode === "register" && kind === "business" && (
                  <>
                    <div>
                      <label htmlFor="auth-unit" className="h-label">
                        Unit name
                      </label>
                      <input
                        id="auth-unit"
                        className="h-input"
                        value={unit}
                        onChange={(e) => setUnit(e.target.value)}
                        required
                        aria-invalid={Boolean(unitIssue)}
                        aria-describedby={unitIssue ? "auth-unit-error" : undefined}
                      />
                      {unitIssue && (
                        <p id="auth-unit-error" className="mt-1 text-sm font-medium text-[var(--h-danger)]">
                          {unitIssue}
                        </p>
                      )}
                    </div>
                    <div className="grid gap-3 sm:grid-cols-2">
                      <div>
                        <label htmlFor="auth-city" className="h-label">
                          City <span className="font-normal text-[var(--h-ink-soft)]">(optional)</span>
                        </label>
                        <input
                          id="auth-city"
                          className="h-input"
                          value={city}
                          onChange={(e) => setCity(e.target.value)}
                          autoComplete="address-level2"
                        />
                      </div>
                      <div>
                        <label htmlFor="auth-gstin" className="h-label">
                          GSTIN <span className="font-normal text-[var(--h-ink-soft)]">(optional)</span>
                        </label>
                        <input
                          id="auth-gstin"
                          className="h-input"
                          value={gstin}
                          onChange={(e) => setGstin(e.target.value.toUpperCase())}
                          maxLength={15}
                          autoCapitalize="characters"
                          spellCheck={false}
                        />
                      </div>
                    </div>
                    <p className="h-help flex gap-1.5">
                      <Info className="mt-0.5 size-3.5 shrink-0" aria-hidden />
                      Business verification is a mock format check only; it does not verify documents or registry records.
                    </p>
                  </>
                )}

                {mode === "register" && kind === "trial" && (
                  <p className="h-info-note flex gap-2">
                    <Sparkles className="mt-0.5 size-4 shrink-0" aria-hidden />
                    <span>Trial data is fictional. No outbound WhatsApp action is available in a trial workspace.</span>
                  </p>
                )}

                {error && (
                  <p role="alert" className="h-alert flex gap-2">
                    <TriangleAlert className="mt-0.5 size-4 shrink-0" aria-hidden />
                    <span>{error}</span>
                  </p>
                )}
                {notice && (
                  <p role="status" className="h-info-note">
                    {notice}
                  </p>
                )}

                <button
                  type="submit"
                  className="h-btn h-btn-primary w-full"
                  disabled={busy || (mode === "register" && !kind)}
                  aria-busy={busy}
                >
                  {busy && <Loader2 className="size-4 animate-spin" aria-hidden />}
                  {busy
                    ? mode === "login"
                      ? "Signing in…"
                      : "Creating workspace…"
                    : mode === "login"
                      ? "Sign in"
                      : kind === "trial"
                        ? "Create trial workspace"
                        : "Create account"}
                </button>
              </form>

              {mode === "login" && trialOffered && canRegister && (
                <div className="rounded-xl border border-[#d8b06d] bg-[linear-gradient(135deg,#fbf2df,#f7f4ec)] p-3.5">
                  <p className="h-kicker">New here?</p>
                  <p className="mt-1 text-sm leading-relaxed text-[var(--h-ink-soft)]">
                    Start with a fictional trial workspace and see the desk with sample suppliers, rates and contacts.
                    Outbound actions stay off.
                  </p>
                  <button type="button" className="h-btn h-btn-brass mt-2.5 w-full" onClick={startTrial}>
                    <Sparkles aria-hidden /> Try a trial workspace
                  </button>
                </div>
              )}

              {mode === "login" && (
                <details className="rounded-xl border border-[var(--h-line)] bg-[var(--h-paper-muted)]/60 p-3 text-sm">
                  <summary className="cursor-pointer font-semibold text-[var(--h-navy)]">Forgot your password?</summary>
                  <p className="mt-2 text-sm leading-relaxed text-[var(--h-ink-soft)]">
                    This staging build has no self-service reset and sends no email. Ask the staging operator to reset
                    it from the server; that also signs out every existing session of the account.
                  </p>
                </details>
              )}
            </section>

            <div className="mt-4">
              <HostedAvailabilityNotice />
            </div>
          </div>
        </main>
      </div>
    </div>
  );
}

function trialsLanguage(trialOffered: boolean, canRegister: boolean): boolean {
  return trialOffered && canRegister;
}

// Keep the imported RegistrationKind type referenced for downstream type-only checks of the submission union.
export type AuthRegistrationKind = RegistrationKind;
