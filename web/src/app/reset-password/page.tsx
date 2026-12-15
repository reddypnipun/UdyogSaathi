"use client";
import { useState } from "react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { KeyRound, Loader2 } from "lucide-react";
import { AuthFrame, Field, FormError, inputClass } from "@/components/auth/auth-frame";
import { Button } from "@/components/ui/button";
import { authErrorWords, useAuth } from "@/lib/auth";

// Opened from the reset email: Supabase signs the user in from the link, then they choose a new password.
export default function ResetPasswordPage() {
  const { ready, session, setNewPassword } = useAuth();
  const router = useRouter();
  const [password, setPassword] = useState("");
  const [again, setAgain] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  return (
    <AuthFrame title="Choose a new password">
      {ready && !session ? (
        <div className="flex flex-col gap-4">
          <FormError message="This reset link has expired or was already used." />
          <Link href="/forgot-password" className="text-sm font-semibold text-primary hover:underline">
            Send a new link
          </Link>
        </div>
      ) : (
        <form
          className="flex flex-col gap-4"
          onSubmit={async (e) => {
            e.preventDefault();
            setError(null);
            if (password.length < 8) return setError("Use a password of at least 8 characters.");
            if (password !== again) return setError("The two passwords do not match.");
            setBusy(true);
            try {
              await setNewPassword(password);
              router.replace("/");
            } catch (err) {
              setError(authErrorWords(err));
              setBusy(false);
            }
          }}
        >
          <Field label="New password">
            <input className={inputClass} type="password" autoComplete="new-password" required minLength={8} value={password} onChange={(e) => setPassword(e.target.value)} />
          </Field>
          <Field label="Type it again">
            <input className={inputClass} type="password" autoComplete="new-password" required value={again} onChange={(e) => setAgain(e.target.value)} />
          </Field>
          <FormError message={error} />
          <Button type="submit" size="lg" disabled={busy || !ready}>
            {busy ? <Loader2 className="animate-spin" /> : <KeyRound />} Save password
          </Button>
        </form>
      )}
    </AuthFrame>
  );
}
