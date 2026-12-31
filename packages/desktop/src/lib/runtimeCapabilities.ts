// What a run on this computer can really do, from the engine's one inventory
// (openadapt_desktop/runtime_capabilities.py).
import { useEffect, useState } from "react";
import { CMD, engineTry } from "./engine";
import type { RuntimeCapability, RuntimeCapabilityReport } from "./types";

export type RuntimeCapabilities = RuntimeCapabilityReport["capabilities"];

/** The inventory, or null until the engine answers (or when it can't). */
export function useRuntimeCapabilities(): RuntimeCapabilities | null {
  const [found, setFound] = useState<RuntimeCapabilities | null>(null);
  useEffect(() => {
    let cancelled = false;
    void engineTry<RuntimeCapabilityReport | null>(
      CMD.GET_RUNTIME_CAPABILITIES,
      {},
      null,
    ).then((report) => {
      if (!cancelled) setFound(report?.capabilities ?? null);
    });
    return () => {
      cancelled = true;
    };
  }, []);
  return found;
}

/** Until the engine answers, a control is unavailable rather than assumed. */
export function capabilityOf(
  found: RuntimeCapabilities | null,
  name: keyof RuntimeCapabilities,
): RuntimeCapability {
  return (
    found?.[name] ?? {
      available: false,
      reason: "Desktop hasn't checked whether this works here yet.",
    }
  );
}
