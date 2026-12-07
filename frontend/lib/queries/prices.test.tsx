import { QueryClientProvider } from "@tanstack/react-query";
import { renderHook, waitFor } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { PriceStatus } from "@/lib/api/client";
import { PRICE_STATUS_POLL_MS, usePriceStatus } from "@/lib/queries/prices";
import { createTestQueryClient } from "@/tests/helpers/test-utils";
import { mockPriceStatus } from "@/tests/mocks/handlers";
import { server } from "@/tests/mocks/server";

const running: PriceStatus = { ...mockPriceStatus, running: true };

/** Serve `sequence` in order, repeating the last entry; returns the GET count. */
function serveStatuses(sequence: PriceStatus[]) {
  const calls = { n: 0 };
  server.use(
    http.get("*/api/v1/prices/status", () => {
      const next = sequence[Math.min(calls.n, sequence.length - 1)];
      calls.n += 1;
      return HttpResponse.json(next);
    }),
  );
  return calls;
}

function setup() {
  const qc = createTestQueryClient();
  const spy = vi.spyOn(qc, "invalidateQueries");
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={qc}>{children}</QueryClientProvider>
  );
  const hook = renderHook(() => usePriceStatus(), { wrapper });
  const holdingsInvalidations = () =>
    spy.mock.calls.filter(([f]) => JSON.stringify(f?.queryKey) === '["holdings"]').length;
  return { ...hook, spy, holdingsInvalidations };
}

describe("usePriceStatus (lib/queries/prices.ts)", () => {
  beforeEach(() => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  it("invalidates the price queries once when running goes true to false", async () => {
    const calls = serveStatuses([running, running, mockPriceStatus]);
    const { result, spy, holdingsInvalidations } = setup();

    await waitFor(() => expect(result.current.data?.running).toBe(true));
    expect(holdingsInvalidations()).toBe(0);

    await vi.advanceTimersByTimeAsync(PRICE_STATUS_POLL_MS);
    await waitFor(() => expect(calls.n).toBe(2));
    expect(holdingsInvalidations()).toBe(0);

    await vi.advanceTimersByTimeAsync(PRICE_STATUS_POLL_MS);
    await waitFor(() => expect(result.current.data?.running).toBe(false));
    expect(holdingsInvalidations()).toBe(1);
    for (const key of ["portfolio", "dashboards", "net-worth", "rebalancing", "instruments"]) {
      expect(spy).toHaveBeenCalledWith({ queryKey: [key] });
    }

    // Idle again: no more polling, no second invalidation.
    await vi.advanceTimersByTimeAsync(PRICE_STATUS_POLL_MS * 3);
    expect(calls.n).toBe(3);
    expect(holdingsInvalidations()).toBe(1);
  });

  it("reads once and never polls or invalidates while idle", async () => {
    const calls = serveStatuses([mockPriceStatus]);
    const { result, holdingsInvalidations } = setup();

    await waitFor(() => expect(result.current.data?.mode).toBe("auto"));
    await vi.advanceTimersByTimeAsync(PRICE_STATUS_POLL_MS * 3);

    expect(calls.n).toBe(1);
    expect(holdingsInvalidations()).toBe(0);
  });
});
