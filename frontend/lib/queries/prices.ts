import { useQuery, useQueryClient, type QueryClient } from "@tanstack/react-query";

import { getPriceStatus, type PriceStatus } from "@/lib/api/client";
import { invalidatePrices } from "@/lib/queries/invalidate";

/** While a sync run is going, or a manual refresh is awaited, re-read the status this often. */
export const PRICE_STATUS_POLL_MS = 3_000;

export const PRICE_STATUS_KEY = ["prices", "status"] as const;

/**
 * The one fetcher behind `["prices","status"]`, so every caller (the hook, the refresh
 * button's wait loop) shares the same transition check: a read that finds `running` false
 * where the cached one said true means a run just landed, so every price-valued cache is
 * invalidated, once. It lives here rather than in a component effect because two
 * components mount the hook on one page and an effect in each would fire twice.
 */
export async function fetchPriceStatus(qc: QueryClient): Promise<PriceStatus> {
  const before = qc.getQueryData<PriceStatus>(PRICE_STATUS_KEY);
  const next = await getPriceStatus();
  if (before?.running && !next.running) invalidatePrices(qc);
  return next;
}

/** Read the status now, through the cache, so every observer sees it. */
export function refetchPriceStatus(qc: QueryClient): Promise<PriceStatus> {
  return qc.fetchQuery({
    queryKey: PRICE_STATUS_KEY,
    queryFn: () => fetchPriceStatus(qc),
    staleTime: 0,
  });
}

/**
 * The sync scheduler's status. Read once on mount; polled every ~3 s only while a run is
 * going, and the price-valued caches reload when a run ends: the "just started the app"
 * case, where the boot catch-up lands after the pages first rendered.
 */
export function usePriceStatus() {
  const qc = useQueryClient();
  return useQuery({
    queryKey: PRICE_STATUS_KEY,
    queryFn: () => fetchPriceStatus(qc),
    refetchInterval: (query) =>
      query.state.data?.running ? PRICE_STATUS_POLL_MS : false,
  });
}
