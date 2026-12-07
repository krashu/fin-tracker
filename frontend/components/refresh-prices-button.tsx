"use client";

/**
 * Sync-icon button that asks the backend's price scheduler for a run now (ADR-0022).
 * The scheduler already syncs on its own (boot catch-up, a daily slot, nudges after
 * saves), so this is the manual override, and the control doubles as the pages' price
 * status: it says when prices were last updated and when a run is under way.
 *
 * After a 202 the click waits for a run that STARTED after it to finish: it re-reads the
 * status every few seconds, then invalidates every price-valued cache. A run that never
 * shows up within `WAIT_FOR_RUN_MS` (the scheduler coalesced the request, or the run
 * was too quick to see) invalidates anyway, so the click always ends in a reload.
 *
 *  • 429 (asked too recently) → the button disables until the wait is over. The wait
 *    comes from the status' `refresh_available_at`: the app calls the API cross-origin and
 *    the server does not expose `Retry-After`, so a browser cannot read that header (it is
 *    still honoured when something does hand it over, e.g. a same-origin deployment).
 *  • A failed status read while waiting is not a failed refresh: the run started, so the
 *    wait keeps polling. If the status never answers, the click ends in "couldn't confirm"
 *    rather than "couldn't start", and the caches reload either way.
 *  • 409, or `mode: "off"` → no button, just "Price refresh is off".
 */
import { useEffect, useReducer, useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";

import {
  ApiError,
  PriceRefreshCooldownError,
  type PriceRun,
  type PriceStatus,
  refreshPrices,
} from "@/lib/api/client";
import { parseUtcInstant } from "@/lib/dates";
import { invalidatePrices } from "@/lib/queries/invalidate";
import {
  PRICE_STATUS_KEY,
  PRICE_STATUS_POLL_MS,
  refetchPriceStatus,
  usePriceStatus,
} from "@/lib/queries/prices";
import { cn } from "@/lib/utils";
import { Button } from "@/components/ui/button";
import { IconRefresh } from "@/components/icons";
import {
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from "@/components/ui/tooltip";

/** How long a click waits for its run to appear and finish before reloading anyway. */
export const WAIT_FOR_RUN_MS = 30_000;

function formatClock(ms: number): string {
  return new Date(ms).toLocaleTimeString("en-IN", {
    hour: "numeric",
    minute: "2-digit",
  });
}

function formatStamp(d: Date): string {
  return d.toLocaleString("en-IN", {
    day: "numeric",
    month: "short",
    hour: "numeric",
    minute: "2-digit",
  });
}

/** A run that started after `before` (a `started_at`, or null for "no run yet") and is done. */
function finishedAfter(run: PriceRun | null, before: string | null): boolean {
  if (!run || !run.finished_at) return false;
  return (
    before === null ||
    parseUtcInstant(run.started_at).getTime() > parseUtcInstant(before).getTime()
  );
}

/** The refresh was accepted, but the status could not be read when the wait ran out. */
class LostTrackOfRunError extends Error {
  constructor() {
    super("lost track of the price run");
    this.name = "LostTrackOfRunError";
  }
}

/**
 * Wait for a run started after the click to finish, up to `WAIT_FOR_RUN_MS`. A failed
 * status read is skipped and tried again; if the last read before the deadline still
 * failed, the run's fate is unknown and this throws `LostTrackOfRunError`.
 */
async function waitForRun(
  qc: ReturnType<typeof useQueryClient>,
  before: string | null,
): Promise<void> {
  const deadline = Date.now() + WAIT_FOR_RUN_MS;
  let lastReadFailed = false;
  while (Date.now() < deadline) {
    await new Promise((resolve) => setTimeout(resolve, PRICE_STATUS_POLL_MS));
    try {
      const status = await refetchPriceStatus(qc);
      lastReadFailed = false;
      if (!status.running && finishedAfter(status.last_run, before)) return;
    } catch {
      lastReadFailed = true;
    }
  }
  if (lastReadFailed) throw new LostTrackOfRunError();
}

/** True until `until` (epoch ms) passes, re-rendering the moment it does. */
function useActiveUntil(until: number | null): boolean {
  const [, rerender] = useReducer((n: number) => n + 1, 0);
  useEffect(() => {
    if (until === null) return;
    const ms = until - Date.now();
    if (ms <= 0) return;
    const t = setTimeout(rerender, ms);
    return () => clearTimeout(t);
  }, [until]);
  return until !== null && Date.now() < until;
}

function availableAtMs(status: PriceStatus | undefined): number | null {
  return status?.refresh_available_at
    ? parseUtcInstant(status.refresh_available_at).getTime()
    : null;
}

export function RefreshPricesButton() {
  const qc = useQueryClient();
  const { data: status } = usePriceStatus();
  // From a 429: the wait the server named, and whether we hit one at all.
  const [retryUntil, setRetryUntil] = useState<number | null>(null);
  const [tooSoon, setTooSoon] = useState(false);
  const [refusedOff, setRefusedOff] = useState(false);

  const mutation = useMutation({
    mutationFn: async () => {
      // The last run's start BEFORE the click: a newer one is ours (or at least fresher).
      const before = (await refetchPriceStatus(qc)).last_run?.started_at ?? null;
      await refreshPrices();
      try {
        await waitForRun(qc, before);
      } finally {
        // Reload whatever the outcome: the run was accepted, so values may have changed.
        invalidatePrices(qc);
      }
    },
    onMutate: () => {
      setTooSoon(false);
      setRetryUntil(null);
    },
    onError: (err) => {
      if (err instanceof PriceRefreshCooldownError) {
        setTooSoon(true);
        if (err.retryAfterSeconds !== null) {
          setRetryUntil(Date.now() + err.retryAfterSeconds * 1000);
        }
        // Also picks up `refresh_available_at`, the other source of the wait.
        qc.invalidateQueries({ queryKey: PRICE_STATUS_KEY });
      } else if (err instanceof ApiError && err.status === 409) {
        setRefusedOff(true);
      }
    },
  });

  const waitUntil = Math.max(retryUntil ?? 0, availableAtMs(status) ?? 0) || null;
  const coolingDown = useActiveUntil(waitUntil);

  if (refusedOff || status?.mode === "off") {
    return (
      <span className="text-[11px] leading-none whitespace-nowrap text-muted-foreground">
        Price refresh is off
      </span>
    );
  }

  const updating = mutation.isPending || status?.running === true;
  const finishedAt = status?.last_run?.finished_at ?? null;
  const lostTrack = mutation.error instanceof LostTrackOfRunError;
  const failedToStart =
    mutation.isError &&
    !lostTrack &&
    !(mutation.error instanceof ApiError && [409, 429].includes(mutation.error.status));
  // Said only when a run actually wrote prices; a failed or empty one updated nothing.
  const lastRun = status?.last_run ?? null;
  const updatedPrices =
    lastRun !== null &&
    (lastRun.outcome === "ok" || lastRun.outcome === "partial") &&
    lastRun.rows_written > 0;

  let caption: string | null = null;
  let captionTone = "text-muted-foreground";
  if (failedToStart) {
    caption = "Couldn’t start a price refresh.";
    captionTone = "text-neg";
  } else if (updating) {
    caption = "Prices updating…";
  } else if (lostTrack) {
    caption = "Refresh requested; couldn’t confirm it finished.";
  } else if (tooSoon && (coolingDown || waitUntil === null)) {
    caption =
      waitUntil !== null
        ? `Refresh again at ${formatClock(waitUntil)}`
        : "A refresh was requested recently. Try again shortly.";
  } else if (finishedAt) {
    caption = `${updatedPrices ? "Prices updated" : "Last price check"} ${formatStamp(parseUtcInstant(finishedAt))}`;
  }

  const tooltipText = updating
    ? "Updating prices…"
    : coolingDown && waitUntil !== null
      ? `Refresh available again at ${formatClock(waitUntil)}`
      : "Refresh prices now";

  return (
    <div className="flex items-center gap-2">
      <span
        role="status"
        aria-live="polite"
        className={cn("text-[11px] leading-none whitespace-nowrap", captionTone)}
      >
        {caption}
      </span>

      <TooltipProvider delayDuration={150}>
        <Tooltip>
          <TooltipTrigger asChild>
            <Button
              type="button"
              variant="outline"
              size="icon-sm"
              onClick={() => mutation.mutate()}
              disabled={updating || coolingDown}
              aria-label="Refresh prices"
              title={tooltipText}
            >
              <IconRefresh className={cn("size-4", updating && "animate-spin")} />
            </Button>
          </TooltipTrigger>
          <TooltipContent side="bottom">{tooltipText}</TooltipContent>
        </Tooltip>
      </TooltipProvider>
    </div>
  );
}
