"use client";

/**
 * Amber banner for what the last price sync could not do (ADR-0022): one short line per
 * error category on the last run, plus one per instrument with a split the price feed
 * reports that no bonus row records. Renders nothing for a clean status, so it can sit
 * under a page header unconditionally.
 *
 * `last_run.error_categories` covers every user's keys, while `instruments` is only the
 * caller's own. So the `not_found` line names the caller's failing symbols and is dropped
 * when there are none: someone else's missing price is not theirs to act on.
 *
 * `showUpdating` adds a quiet "Updating prices…" line while a run is going. Pages that
 * already mount the refresh button (which says so itself) leave it off.
 */
import type { PriceErrorCategory, PriceStatus } from "@/lib/api/client";
import { usePriceStatus } from "@/lib/queries/prices";

function categoryLine(category: PriceErrorCategory, status: PriceStatus): string | null {
  switch (category) {
    case "tls":
      return "A TLS proxy is blocking price feeds. See frontend/certs/README.md.";
    case "network":
      return "Price feeds could not be reached.";
    case "rate_limited":
      // Only `auto` has a daily run; in `manual` the next one is whenever someone asks.
      return status.mode === "auto"
        ? "A price feed is rate-limiting us; it will retry at the next daily refresh."
        : "A price feed is rate-limiting us; prices stay as they are until the next refresh.";
    case "upstream":
      return "A price feed returned an error; it will be tried again at the next refresh.";
    case "not_found": {
      const symbols = status.instruments
        .filter((i) => i.error_category === "not_found")
        .map((i) => i.symbol);
      return symbols.length > 0 ? `No price was found for ${symbols.join(", ")}.` : null;
    }
  }
}

/** Every line the banner would show; empty when there is nothing to say. */
export function priceStatusLines(status: PriceStatus | undefined): string[] {
  if (!status) return [];
  const lines = (status.last_run?.error_categories ?? [])
    .map((c) => categoryLine(c, status))
    .filter((line): line is string => line !== null);
  for (const i of status.instruments) {
    if (i.unmatched_split) {
      lines.push(
        `${i.symbol}: a ${i.unmatched_split.ratio} split on ${i.unmatched_split.date} is not recorded as a bonus.`,
      );
    }
  }
  return lines;
}

export function PriceStatusBanner({ showUpdating = false }: { showUpdating?: boolean } = {}) {
  const { data } = usePriceStatus();
  const lines = priceStatusLines(data);
  const updating = showUpdating && data?.running === true;
  if (lines.length === 0 && !updating) return null;
  return (
    <>
      {updating ? (
        <p role="status" className="mb-4 text-[12px] text-muted-foreground">
          Updating prices…
        </p>
      ) : null}
      {lines.length > 0 ? (
        <div
          role="region"
          aria-label="Price feed problems"
          className="mb-4 rounded-md border border-amber-500/30 bg-amber-500/10 px-3 py-2 text-[12px] text-amber-800 dark:text-amber-300"
        >
          <ul className="flex flex-col gap-0.5">
            {lines.map((line) => (
              <li key={line}>{line}</li>
            ))}
          </ul>
        </div>
      ) : null}
    </>
  );
}
