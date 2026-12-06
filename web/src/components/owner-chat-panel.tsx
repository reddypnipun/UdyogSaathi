"use client";
import { useEffect, useRef } from "react";
import { api } from "@/lib/api";
import { usePoll } from "@/lib/use-poll";
import type { OwnerOutbox } from "@/lib/types";

// Phone-shaped panel showing what the agent sent the owner (GET /owner/outbox), as WhatsApp bubbles.
export function OwnerChatPanel() {
  const { data, error } = usePoll(() => api.get<OwnerOutbox>("/owner/outbox"));
  const endRef = useRef<HTMLDivElement>(null);
  const count = data?.length ?? 0;
  useEffect(() => {
    endRef.current?.scrollIntoView({ behavior: "smooth", block: "end" });
  }, [count]);

  return (
    <div className="mx-auto w-full max-w-sm rounded-[2rem] border-8 border-slate-900 bg-slate-900 shadow-xl">
      <div className="rounded-t-[1.4rem] bg-emerald-800 px-4 py-3 text-white">
        <div className="font-semibold">UdyogSaathi agent</div>
        <div className="text-xs opacity-80">Owner&apos;s WhatsApp</div>
      </div>
      <div className="h-[min(28rem,calc(100vh-14rem))] min-h-64 overflow-y-auto bg-[#efeae2] px-3 py-3 rounded-b-[1.4rem] flex flex-col gap-2">
        {!data && !error && <p className="text-sm text-slate-500 text-center mt-8">Loading messages...</p>}
        {error && !data && <p className="text-sm text-red-700">{error}</p>}
        {data?.length === 0 && <p className="text-sm text-slate-500 text-center mt-8">No messages yet</p>}
        {data?.map((m, i) => (
          <div key={i} className="step-in max-w-[85%] self-start rounded-lg rounded-tl-none bg-white px-3 py-2 text-base shadow-sm whitespace-pre-wrap">
            {m}
          </div>
        ))}
        <div ref={endRef} />
      </div>
    </div>
  );
}
