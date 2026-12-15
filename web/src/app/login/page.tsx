"use client";
import { Suspense, useEffect, useState } from "react";
import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { Loader2, LogIn } from "lucide-react";
import { AuthFrame, Field, FormError, inputClass } from "@/components/auth/auth-frame";
import { TrialButton } from "@/components/auth/trial-button";
import { Button } from "@/components/ui/button";
import { authErrorWords, useAuth } from "@/lib/auth";

export default function LoginPage() {
  return (
    <AuthFrame title="Log in" subtitle="Welcome back. Your rates, enquiries and approvals are waiting.">
      <Suspense>
        <LoginForm />
      </Suspense>
    </AuthFrame>
  );
}

// Only a path inside this app, never another site.
function safeNext(raw: string | null): string {
  return raw && raw.startsWith("/") && !raw.startsWith("//") ? raw : "/";
}

function LoginForm() {
  const { session, signIn } = useAuth();
  const router = useRouter();
  const next = safeNext(useSearchParams().get("next"));
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (session) router.replace(next);
  }, [session, next, router]);

  return (
    <div className="flex flex-col gap-6">
      <form
        className="flex flex-col gap-4"
        onSubmit={async (e) => {
          e.preventDefault();
          setError(null);
          setBusy(true);
          try {
            await signIn(email.trim(), password);
          } catch (err) {
            setError(authErrorWords(err));
            setBusy(false);
          }
        }}
      >
        <Field label="Email">
          <input className={inputClass} type="email" autoComplete="email" required value={email} onChange={(e) => setEmail(e.target.value)} />
        </Field>
        <Field
          label="Password"
          hint={
            <Link href="/forgot-password" className="text-sm font-normal text-primary hover:underline">
              Forgot password?
            </Link>
          }
        >
          <input
            className={inputClass}
            type="password"
            autoComplete="current-password"
            required
            value={password}
            onChange={(e) => setPassword(e.target.value)}
          />
        </Field>
        <FormError message={error} />
        <Button type="submit" size="lg" disabled={busy}>
          {busy ? <Loader2 className="animate-spin" /> : <LogIn />} Log in
        </Button>
        <p className="text-center text-sm text-muted-foreground">
          New here?{" "}
          <Link href="/register" className="font-semibold text-primary hover:underline">
            Create an account
          </Link>
        </p>
      </form>
      <TrialButton onError={setError} />
    </div>
  );
}
