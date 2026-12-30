import { useEffect, useState } from "react";

export const POLL_MS = 3000;

/**
 * Load now, then again `every` ms after each reply, so requests never pile up. Data is tagged
 * with its key: one incident's answer is never shown under another.
 */
export function usePoll<T>(key: string, load: () => Promise<T>, every: number | null = POLL_MS) {
  const [state, setState] = useState<{ key: string; data?: T; error?: string }>({ key });

  useEffect(() => {
    let stopped = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const tick = async () => {
      try {
        const data = await load();
        if (!stopped) setState({ key, data });
      } catch (error) {
        const message = error instanceof Error ? error.message : "request failed";
        // Keep the last good data on screen, next to the error.
        if (!stopped) {
          setState((old) => ({ ...(old.key === key ? old : {}), key, error: message }));
        }
      }
      if (!stopped && every !== null) timer = setTimeout(() => void tick(), every);
    };
    void tick();
    return () => {
      stopped = true;
      clearTimeout(timer);
    };
    // load is recreated on every render; key says when it really changed.
  }, [key, every]);

  return state.key === key ? state : { key };
}
