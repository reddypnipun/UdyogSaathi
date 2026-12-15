"use client";
import { useState } from "react";
import Link from "next/link";
import { Loader2, Mail } from "lucide-react";
import { AuthFrame, Field, FormError, FormOk, inputClass } from "@/components/auth/auth-frame";
import { Button } from "@/components/ui/button";
import { authErrorWords, useAuth } from "@/lib/auth";

export default function ForgotPasswordPage() {
  const { sendReset } = useAuth();
  const [email, setEmail] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [ok, setOk] = useState<string | null>(null);

  return (
    <AuthFrame title="Reset your password" subtitle="We will email you a link to set a new one.">
      <form
        className="flex flex-col gap-4"
        onSubmit={async (e) => {
          e.preventDefault();
          setError(null);
          setBusy(true);
          try {
            await sendReset(email.trim());
            // Same words whether or not the email has an account.
            setOk(`If ${email.trim()} has an account, a reset link is on its way. Check your inbox and spam folder.`);
          } catch (err) {
            setError(authErrorWords(err));
          } finally {
            setBusy(false);
          }
        }}
      >
        <Field label="Email">
          <input className={inputClass} type="email" autoComplete="email" required value={email} onChange={(e) => setEmail(e.target.value)} />
        </Field>
        <FormError message={error} />
        <FormOk message={ok} />
        <Button type="submit" size="lg" disabled={busy}>
          {busy ? <Loader2 className="animate-spin" /> : <Mail />} Send reset link
        </Button>
        <Link href="/login" className="text-center text-sm font-semibold text-primary hover:underline">
          Back to log in
        </Link>
      </form>
    </AuthFrame>
  );
}
