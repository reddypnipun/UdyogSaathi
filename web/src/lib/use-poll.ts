"use client";
import { useCallback, useEffect, useRef, useState } from "react";

// Poll an API call every `ms` (default 2 s, plan rule).
// - Only the newest request may update the state: an older answer that arrives late (a slow poll racing a manual
//   refresh) is dropped, so it never overwrites newer data.
// - A failed poll keeps the last good data (no empty flash during the demo) and sets `error`, so the screen can say
//   the data may be out of date.
// - `key` names what is being polled (a run id, an enquiry id). When it changes, the old data is dropped at once and
//   answers for the old key are ignored, so one run's or enquiry's data never shows under another.
export function usePoll<T>(fn: () => Promise<T>, ms = 2000, enabled = true, key: string | null = null) {
  const [state, setState] = useState<{ key: string | null; data: T | undefined; error: string | null; loading: boolean }>(
    { key, data: undefined, error: null, loading: true }
  );
  const fnRef = useRef(fn);
  const keyRef = useRef(key);
  const seq = useRef(0);
  useEffect(() => {
    fnRef.current = fn;
  });

  const refresh = useCallback(async () => {
    const mine = ++seq.current;
    const forKey = keyRef.current;
    try {
      const d = await fnRef.current();
      if (mine === seq.current && forKey === keyRef.current) setState({ key: forKey, data: d, error: null, loading: false });
    } catch (e) {
      if (mine === seq.current && forKey === keyRef.current)
        setState((s) => ({
          ...s,
          key: forKey,
          data: s.key === forKey ? s.data : undefined, // never keep another key's data under this key
          error: e instanceof Error ? e.message : String(e),
          loading: false,
        }));
    }
  }, []);

  useEffect(() => {
    // Answers still on their way for the previous key are dropped. The old key's data is hidden by the
    // state.key check below (no setState here), until the first answer for the new key arrives.
    keyRef.current = key;
    seq.current++;
  }, [key]);

  useEffect(() => {
    if (!enabled) return;
    let alive = true;
    let timer: ReturnType<typeof setTimeout>;
    const tick = async () => {
      await refresh();
      if (alive) timer = setTimeout(tick, ms);
    };
    tick();
    return () => {
      alive = false;
      clearTimeout(timer);
    };
  }, [ms, enabled, refresh, key]);

  const current = state.key === key;
  return {
    data: current ? state.data : undefined,
    error: current ? state.error : null,
    loading: current ? state.loading : true,
    refresh,
  };
}
