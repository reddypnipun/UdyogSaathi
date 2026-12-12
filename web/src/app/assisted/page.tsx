"use client";
import Link from "next/link";
import { MessageForm } from "@/components/assisted/message-form";
import { ErrorNote, Loading } from "@/components/state";
import { modeView } from "@/lib/assisted";
import { useCapabilities } from "@/lib/capabilities";

// Assisted WhatsApp: the two ways in, side by side and clearly apart. A message someone else wrote (imported by the
// owner) on the left; the owner's own instruction on the right.
export default function AssistedPage() {
  const { caps, loading, error } = useCapabilities();
  const mode = modeView(caps);
  return (
    <div className="flex flex-col gap-4 max-w-6xl">
      <div>
        <h1 className="text-3xl font-bold">Import &amp; instruct</h1>
        <p className="text-muted-foreground">
          Bring in a WhatsApp message you received, or tell the agent what to do. Approved replies open in your own WhatsApp; you
          press Send there. Then mark them as sent on{" "}
          <Link className="underline" href="/approvals">
            Approvals
          </Link>
          .
        </p>
      </div>
      {loading && !caps && <Loading label="Reading the server's mode" />}
      {error && <ErrorNote message={`Mode unknown (${error}): importing and instructing are off until the server answers.`} />}
      {caps && !caps.assisted_import && !caps.owner_instructions && (
        <ErrorNote message={`${mode.label}: importing messages and instructing the agent are not open on this server.`} />
      )}
      <div className="grid gap-6 lg:grid-cols-2">
        <MessageForm kind="import" enabled={!!caps?.assisted_import} audio={caps?.audio_import === true} />
        <MessageForm kind="instruction" enabled={!!caps?.owner_instructions} />
      </div>
    </div>
  );
}
