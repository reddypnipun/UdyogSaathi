"use client";
import { useState } from "react";
import { Check, Loader2, Send, X } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardFooter, CardHeader, CardTitle } from "@/components/ui/card";
import { Textarea } from "@/components/ui/textarea";
import { dateTimeOf } from "@/lib/format";
import type { ApprovalAction, ApprovalRequest } from "@/lib/types";

const ACTION_LABEL: Record<ApprovalAction, string> = {
  send_quote: "Send quote",
  send_message: "Send message",
  request_rates: "Ask for rates",
  award_order: "Give the order",
};

export function ApprovalCard({
  approval,
  toName,
  busy,
  onDecide,
}: {
  approval: ApprovalRequest;
  toName: string;
  busy: boolean;
  onDecide: (approved: boolean, note: string) => void;
}) {
  const [note, setNote] = useState("");
  return (
    <Card className="gap-4">
      <CardHeader>
        <div className="flex flex-wrap items-center gap-2">
          <Badge variant="outline" className="text-sm bg-amber-100 text-amber-900 border-amber-300">
            {ACTION_LABEL[approval.action] ?? approval.action}
          </Badge>
          <span className="text-sm text-muted-foreground">
            from {approval.run_id} · {dateTimeOf(approval.created_at)}
          </span>
        </div>
        <CardTitle className="text-xl flex items-center gap-2 mt-1">
          <Send className="size-5" /> To {toName}
        </CardTitle>
      </CardHeader>
      <CardContent className="flex flex-col gap-3">
        <div>
          <div className="text-sm text-muted-foreground mb-1">Exactly what will be sent:</div>
          <div className="rounded-xl bg-[#efeae2] p-3">
            <div className="max-w-xl rounded-lg rounded-tr-none bg-[#d9fdd3] px-3 py-2 shadow-sm whitespace-pre-wrap ml-auto w-fit">
              {approval.preview_text}
            </div>
          </div>
        </div>
        <Textarea
          placeholder="Note (optional), e.g. why you reject it"
          value={note}
          onChange={(e) => setNote(e.target.value)}
          disabled={busy}
          className="text-base"
        />
      </CardContent>
      <CardFooter className="gap-3">
        <Button
          size="lg"
          className="bg-emerald-600 hover:bg-emerald-700 text-white"
          disabled={busy}
          onClick={() => onDecide(true, note)}
        >
          {busy ? <Loader2 className="animate-spin" /> : <Check />} Approve and send
        </Button>
        <Button size="lg" variant="outline" disabled={busy} onClick={() => onDecide(false, note)}>
          <X /> Reject
        </Button>
      </CardFooter>
    </Card>
  );
}
