"use client";
import { Suspense, useState } from "react";
import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { MessageSquarePlus } from "lucide-react";
import { RunList } from "@/components/activity/run-list";
import { StepTimeline } from "@/components/activity/step-timeline";
import { OwnerChatPanel } from "@/components/owner-chat-panel";
import { Empty, ErrorNote, Loading } from "@/components/state";
import { Button } from "@/components/ui/button";
import { api } from "@/lib/api";
import { useCapabilities } from "@/lib/capabilities";
import type { AgentRun, AgentStep } from "@/lib/types";
import { usePoll } from "@/lib/use-poll";

// useSearchParams needs a Suspense boundary for the static build.
export default function ActivityPage() {
  return (
    <Suspense fallback={<Loading />}>
      <Activity />
    </Suspense>
  );
}

function Activity() {
  const { caps } = useCapabilities();
  const assisted = !!caps && (caps.assisted_import || caps.owner_instructions);
  const runs = usePoll(() => api.get<AgentRun[]>("/runs"));
  // null = follow the newest run automatically; a click pins a run. ?run=<id> (from Import & instruct) pins one.
  const params = useSearchParams();
  const [pinned, setPinned] = useState<string | null>(() => params.get("run"));
  const selectedId = pinned ?? runs.data?.[0]?.id ?? null;

  // Keyed by the run: switching runs loads the new run at once, shows "Loading" instead of the old run's steps, and
  // drops late answers for the old run. Each answer also remembers its run, as a second check.
  const steps = usePoll(
    async () => {
      const id = selectedId;
      const list = id ? await api.get<AgentStep[]>(`/runs/${encodeURIComponent(id)}/steps`) : [];
      return { runId: id, list };
    },
    2000,
    true,
    selectedId
  );
  const stepsReady = steps.data?.runId === selectedId;
  const shownSteps = stepsReady ? (steps.data?.list ?? []).filter((s) => s.run_id === selectedId) : [];

  return (
    <div className="flex flex-col gap-4 h-full">
      {/* Wraps on a narrow screen: the status keeps its fixed width (no jump between Live and Reconnecting) but moves
          under the title instead of pushing past the edge. */}
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
        <h1 className="text-3xl font-bold">Agent activity</h1>
        <LiveDot ok={!runs.error && !steps.error} />
        {assisted && (
          <Button asChild size="sm" className="ml-auto">
            <Link href="/assisted">
              <MessageSquarePlus /> Import WhatsApp message / Instruct the agent
            </Link>
          </Button>
        )}
      </div>
      <div className="grid gap-6 grid-cols-1 lg:grid-cols-[13rem_minmax(0,1fr)_19rem] 2xl:grid-cols-[16rem_minmax(0,1fr)_22rem]">
        <section>
          <div className="flex items-center justify-between mb-2">
            <h2 className="font-semibold text-muted-foreground">Runs</h2>
            {pinned && (
              <button className="text-sm underline" onClick={() => setPinned(null)}>
                Follow newest
              </button>
            )}
          </div>
          {runs.loading && !runs.error && <Loading />}
          {runs.error && <ErrorNote message={runs.data ? `Not refreshed: ${runs.error}` : runs.error} />}
          {runs.data?.length === 0 && (
            <Empty>
              {caps?.simulation
                ? "No runs yet. Send a WhatsApp message or use Simulate."
                : assisted
                  ? "No runs yet. Import a WhatsApp message or instruct the agent."
                  : "No runs yet."}
            </Empty>
          )}
          {runs.data && runs.data.length > 0 && (
            <RunList runs={runs.data} selectedId={selectedId} onSelect={setPinned} />
          )}
        </section>

        <section className="min-w-0">
          <h2 className="font-semibold text-muted-foreground mb-2">
            What the agent did {selectedId ? `(${selectedId})` : ""}
          </h2>
          {steps.error && <ErrorNote message={steps.error} />}
          {!runs.loading && !selectedId && <Empty>Pick a run to see its steps.</Empty>}
          {selectedId && !stepsReady && !steps.error && <Loading label="Loading steps" />}
          {selectedId && stepsReady && shownSteps.length === 0 && <Empty>No steps yet. The agent is starting.</Empty>}
          {shownSteps.length > 0 && <StepTimeline steps={shownSteps} />}
        </section>

        <section>
          <h2 className="font-semibold text-muted-foreground mb-2">{caps?.simulation ? "Owner's phone" : "Agent notes"}</h2>
          <OwnerChatPanel />
        </section>
      </div>
    </div>
  );
}

// Shows the screen is polling (every 2 s). Colour + word, never colour alone.
function LiveDot({ ok }: { ok: boolean }) {
  return (
    <span
      role="status"
      className={ok ? "flex min-w-32 items-center gap-1.5 text-sm text-emerald-700" : "flex min-w-32 items-center gap-1.5 text-sm text-red-700"}
    >
      <span className={ok ? "size-2.5 rounded-full bg-emerald-500 animate-pulse" : "size-2.5 rounded-full bg-red-500"} />
      {ok ? "Live" : "Reconnecting"}
    </span>
  );
}
