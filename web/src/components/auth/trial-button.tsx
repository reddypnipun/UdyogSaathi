"use client";
import { useState } from "react";
import { useRouter } from "next/navigation";
import { FlaskConical, Loader2 } from "lucide-react";
import { Button } from "@/components/ui/button";
import { authErrorWords, useAuth } from "@/lib/auth";

// "Try a demo": a Supabase anonymous account. The backend gives it a workspace of made-up suppliers and buyers and
// never contacts a real business from it.
export function TrialButton({ onError }: { onError: (m: string | null) => void }) {
  const { startTrial } = useAuth();
  const router = useRouter();
  const [busy, setBusy] = useState(false);
  return (
    <div className="rounded-xl border border-dashed border-brand/60 bg-brand/5 p-4">
      <p className="text-sm">
        <strong>Just looking?</strong> Open a demo factory with sample suppliers, buyers and rates. No email needed.
      </p>
      <Button
        type="button"
        variant="outline"
        className="mt-3 w-full"
        disabled={busy}
        onClick={async () => {
          onError(null);
          setBusy(true);
          try {
            await startTrial();
            router.replace("/");
          } catch (e) {
            onError(authErrorWords(e));
            setBusy(false);
          }
        }}
      >
        {busy ? <Loader2 className="animate-spin" /> : <FlaskConical />} Try the demo
      </Button>
    </div>
  );
}
