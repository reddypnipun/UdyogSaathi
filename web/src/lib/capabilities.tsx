"use client";
// The server's mode, from GET /capabilities only (re-read every 10 s; the API marks it no-store). Never guessed:
// while it is loading or after an error, caps is null and every mode-dependent control stays off ("Mode unknown").
import { createContext, useContext } from "react";
import { api } from "./api";
import type { Capabilities } from "./types";
import { usePoll } from "./use-poll";

type CapsState = { caps: Capabilities | null; loading: boolean; error: string | null };
const CapsContext = createContext<CapsState>({ caps: null, loading: true, error: null });

export function CapabilitiesProvider({ children }: { children: React.ReactNode }) {
  const poll = usePoll(() => api.get<Capabilities>("/capabilities"), 10_000);
  // A failed re-read drops the old answer: an outdated mode must not keep a control usable.
  const caps = poll.error ? null : poll.data ?? null;
  return <CapsContext.Provider value={{ caps, loading: poll.loading, error: poll.error }}>{children}</CapsContext.Provider>;
}

export const useCapabilities = () => useContext(CapsContext);
