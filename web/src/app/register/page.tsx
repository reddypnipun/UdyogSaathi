"use client";
import { useEffect, useState } from "react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { Loader2, UserPlus } from "lucide-react";
import { AuthFrame, Field, FormError, FormOk, inputClass } from "@/components/auth/auth-frame";
import { TrialButton } from "@/components/auth/trial-button";
import { Button } from "@/components/ui/button";
import { authErrorWords, useAuth } from "@/lib/auth";

export default function RegisterPage() {
  const { session, register } = useAuth();
  const router = useRouter();
  const [business, setBusiness] = useState("");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [ok, setOk] = useState<string | null>(null);
  const isTrial = !!session?.user.is_anonymous;

  // A real account signed in already: go to the dashboard. A demo account may stay here to make a real one.
  useEffect(() => {
    if (session && !isTrial) router.replace("/");
  }, [session, isTrial, router]);

  return (
    <AuthFrame title="Create your account" subtitle="Free for your business. Takes a minute.">
      <div className="flex flex-col gap-6">
        <form
          className="flex flex-col gap-4"
          onSubmit={async (e) => {
            e.preventDefault();
            setError(null);
            setOk(null);
            if (password.length < 8) return setError("Use a password of at least 8 characters.");
            setBusy(true);
            try {
              const { needsConfirm } = await register(email.trim(), password, business.trim());
              if (needsConfirm) setOk(`Almost done. We sent a link to ${email.trim()}: open it to finish, then log in.`);
            } catch (err) {
              setError(authErrorWords(err));
            } finally {
              setBusy(false);
            }
          }}
        >
          <Field label="Business name">
            <input
              className={inputClass}
              required
              maxLength={80}
              placeholder="e.g. Shree Ganesh Fabricators"
              autoComplete="organization"
              value={business}
              onChange={(e) => setBusiness(e.target.value)}
            />
          </Field>
          <Field label="Email">
            <input className={inputClass} type="email" autoComplete="email" required value={email} onChange={(e) => setEmail(e.target.value)} />
          </Field>
          <Field label="Password" hint={<span className="text-xs font-normal text-muted-foreground">8 characters or more</span>}>
            <input
              className={inputClass}
              type="password"
              autoComplete="new-password"
              required
              minLength={8}
              value={password}
              onChange={(e) => setPassword(e.target.value)}
            />
          </Field>
          <FormError message={error} />
          <FormOk message={ok} />
          <Button type="submit" size="lg" disabled={busy || !!ok}>
            {busy ? <Loader2 className="animate-spin" /> : <UserPlus />} Create account
          </Button>
          <p className="text-center text-sm text-muted-foreground">
            Have an account?{" "}
            <Link href="/login" className="font-semibold text-primary hover:underline">
              Log in
            </Link>
          </p>
        </form>
        {!isTrial && <TrialButton onError={setError} />}
      </div>
    </AuthFrame>
  );
}
