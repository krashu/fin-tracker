import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { http, HttpResponse } from "msw";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { RefreshPricesButton, WAIT_FOR_RUN_MS } from "./refresh-prices-button";
import type { PriceStatus } from "@/lib/api/client";
import { PRICE_STATUS_POLL_MS } from "@/lib/queries/prices";
import { fireEvent, renderWithProviders, screen, waitFor } from "@/tests/helpers/test-utils";
import { mockPriceStatus } from "@/tests/mocks/handlers";
import { server } from "@/tests/mocks/server";

const OLD_RUN = mockPriceStatus.last_run!;
const NEW_RUN = {
  ...OLD_RUN,
  trigger: "manual" as const,
  started_at: "2026-06-24T07:00:00",
  finished_at: null,
  outcome: null,
};
const NEW_RUN_DONE = { ...NEW_RUN, finished_at: "2026-06-24T07:00:08", outcome: "ok" as const };

function status(over: Partial<PriceStatus>): PriceStatus {
  return { ...mockPriceStatus, ...over };
}

/** Serve `sequence` in order (repeating the last entry), and record POST /prices/refresh. */
function serve(sequence: PriceStatus[], post?: () => Response) {
  const seen = { gets: 0, posts: 0 };
  server.use(
    http.get("*/api/v1/prices/status", () => {
      const next = sequence[Math.min(seen.gets, sequence.length - 1)];
      seen.gets += 1;
      return HttpResponse.json(next);
    }),
    http.post("*/api/v1/prices/refresh", () => {
      seen.posts += 1;
      return post ? post() : HttpResponse.json({ accepted: true }, { status: 202 });
    }),
  );
  return seen;
}

const refreshButton = () => screen.getByRole("button", { name: "Refresh prices" });

function holdingsInvalidations(spy: { mock: { calls: unknown[][] } }) {
  return spy.mock.calls.filter(
    ([f]) => JSON.stringify((f as { queryKey?: unknown })?.queryKey) === '["holdings"]',
  ).length;
}

describe("RefreshPricesButton (components/refresh-prices-button.tsx)", () => {
  it("says when prices were last updated, from the last run", async () => {
    renderWithProviders(<RefreshPricesButton />);
    expect(refreshButton()).toBeInTheDocument();
    expect(await screen.findByText(/^Prices updated /)).toBe(screen.getByRole("status"));
  });

  it.each([
    ["a failed run", { outcome: "failed" as const, rows_written: 0 }, /^Last price check /],
    ["an ok run that wrote nothing", { outcome: "ok" as const, rows_written: 0 }, /^Last price check /],
    ["a partial run that wrote nothing", { outcome: "partial" as const, rows_written: 0 }, /^Last price check /],
    ["a partial run that wrote rows", { outcome: "partial" as const, rows_written: 5 }, /^Prices updated /],
    ["an ok run that wrote rows", { outcome: "ok" as const, rows_written: 40 }, /^Prices updated /],
  ])("captions the last run honestly after %s", async (_label, over, expected) => {
    serve([status({ last_run: { ...OLD_RUN, ...over } })]);
    renderWithProviders(<RefreshPricesButton />);

    expect(await screen.findByText(expected)).toBe(screen.getByRole("status"));
  });

  it("shows 'Prices updating…' while a run is going and disables the button", async () => {
    serve([status({ running: true })]);
    renderWithProviders(<RefreshPricesButton />);

    expect(await screen.findByText("Prices updating…")).toBeInTheDocument();
    expect(refreshButton()).toBeDisabled();
  });

  it("hides the button when the mode is off", async () => {
    serve([status({ mode: "off", next_slot_at: null, last_run: null })]);
    renderWithProviders(<RefreshPricesButton />);

    expect(await screen.findByText("Price refresh is off")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Refresh prices" })).toBeNull();
  });

  it("hides the button when the server answers 409", async () => {
    serve([mockPriceStatus], () =>
      HttpResponse.json({ detail: "price refresh is off" }, { status: 409 }),
    );
    renderWithProviders(<RefreshPricesButton />);
    await screen.findByText(/^Prices updated /);

    fireEvent.click(refreshButton());

    expect(await screen.findByText("Price refresh is off")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Refresh prices" })).toBeNull();
  });

  it("on a 429 shows when it can run again and disables the button", async () => {
    serve([mockPriceStatus], () =>
      HttpResponse.json(
        { detail: "a price refresh was requested recently" },
        { status: 429, headers: { "Retry-After": "300" } },
      ),
    );
    renderWithProviders(<RefreshPricesButton />);
    await screen.findByText(/^Prices updated /);

    fireEvent.click(refreshButton());

    expect(await screen.findByText(/^Refresh again at /)).toBeInTheDocument();
    expect(refreshButton()).toBeDisabled();
  });

  it("is disabled from the start while the status reports a cooldown", async () => {
    const soon = new Date(Date.now() + 5 * 60_000).toISOString().replace(/\.\d+Z$/, "");
    serve([status({ refresh_available_at: soon })]);
    renderWithProviders(<RefreshPricesButton />);

    await waitFor(() => expect(refreshButton()).toBeDisabled());
  });

  it("does not trigger setState-in-render when another component mounts useQuery", async () => {
    const errorSpy = vi.spyOn(console, "error").mockImplementation(() => {});

    function SiblingWithQuery() {
      useQuery({
        queryKey: ["spend-by-tag", { month: "2026-11" }],
        queryFn: async () => ({ items: [] }),
      });
      return <div>Sibling</div>;
    }

    function Harness() {
      const [showSibling, setShowSibling] = useState(false);
      return (
        <div>
          <RefreshPricesButton />
          <button type="button" onClick={() => setShowSibling(true)}>
            Mount sibling
          </button>
          {showSibling ? <SiblingWithQuery /> : null}
        </div>
      );
    }

    const { user } = renderWithProviders(<Harness />);
    await user.click(screen.getByRole("button", { name: "Mount sibling" }));
    expect(await screen.findByText("Sibling")).toBeInTheDocument();

    const setStateWarnings = errorSpy.mock.calls.filter((args) =>
      args.some((arg) => typeof arg === "string" && arg.includes("Cannot update a component")),
    );
    expect(setStateWarnings).toHaveLength(0);
    errorSpy.mockRestore();
  });

  describe("waiting for the run", () => {
    beforeEach(() => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
    });
    afterEach(() => {
      vi.useRealTimers();
    });

    it("posts to /prices/refresh, polls, and invalidates when the new run finishes", async () => {
      // mount, pre-click read, then: new run going, new run done.
      const seen = serve([
        mockPriceStatus,
        mockPriceStatus,
        status({ running: true, last_run: NEW_RUN }),
        status({ last_run: NEW_RUN_DONE }),
      ]);
      const { queryClient } = renderWithProviders(<RefreshPricesButton />);
      await screen.findByText(/^Prices updated /);
      const spy = vi.spyOn(queryClient, "invalidateQueries");

      fireEvent.click(refreshButton());
      await waitFor(() => expect(seen.posts).toBe(1));
      expect(await screen.findByText("Prices updating…")).toBeInTheDocument();
      expect(holdingsInvalidations(spy)).toBe(0);

      await vi.advanceTimersByTimeAsync(PRICE_STATUS_POLL_MS);
      await waitFor(() => expect(seen.gets).toBe(3));
      expect(holdingsInvalidations(spy)).toBe(0);

      await vi.advanceTimersByTimeAsync(PRICE_STATUS_POLL_MS);
      await waitFor(() => expect(holdingsInvalidations(spy)).toBeGreaterThan(0));
      for (const key of ["portfolio", "dashboards", "net-worth"]) {
        expect(spy).toHaveBeenCalledWith({ queryKey: [key] });
      }
      await waitFor(() => expect(screen.queryByText("Prices updating…")).toBeNull());
    });

    /** Like `serve`, but a `"fail"` entry answers 500 instead of a status. */
    function serveWithFailures(sequence: (PriceStatus | "fail")[]) {
      const seen = { gets: 0, posts: 0 };
      server.use(
        http.get("*/api/v1/prices/status", () => {
          const next = sequence[Math.min(seen.gets, sequence.length - 1)];
          seen.gets += 1;
          return next === "fail"
            ? HttpResponse.json({ detail: "boom" }, { status: 500 })
            : HttpResponse.json(next);
        }),
        http.post("*/api/v1/prices/refresh", () => {
          seen.posts += 1;
          return HttpResponse.json({ accepted: true }, { status: 202 });
        }),
      );
      return seen;
    }

    it("keeps polling through a failed status read and still invalidates when the run ends", async () => {
      // mount, pre-click read, then: a blip, the run going, the run done.
      const seen = serveWithFailures([
        mockPriceStatus,
        mockPriceStatus,
        "fail",
        status({ running: true, last_run: NEW_RUN }),
        status({ last_run: NEW_RUN_DONE }),
      ]);
      const { queryClient } = renderWithProviders(<RefreshPricesButton />);
      await screen.findByText(/^Prices updated /);
      const spy = vi.spyOn(queryClient, "invalidateQueries");

      fireEvent.click(refreshButton());
      await waitFor(() => expect(seen.posts).toBe(1));
      for (let i = 0; i < 3; i += 1) {
        await vi.advanceTimersByTimeAsync(PRICE_STATUS_POLL_MS);
      }

      await waitFor(() => expect(holdingsInvalidations(spy)).toBeGreaterThan(0));
      expect(screen.queryByText("Couldn’t start a price refresh.")).toBeNull();
      await waitFor(() => expect(screen.queryByText("Prices updating…")).toBeNull());
      expect(screen.queryByText(/confirm/)).toBeNull();
    });

    it("says it lost track, not that it couldn't start, when the status never comes back", async () => {
      const seen = serveWithFailures([mockPriceStatus, mockPriceStatus, "fail"]);
      const { queryClient } = renderWithProviders(<RefreshPricesButton />);
      await screen.findByText(/^Prices updated /);
      const spy = vi.spyOn(queryClient, "invalidateQueries");

      fireEvent.click(refreshButton());
      await waitFor(() => expect(seen.posts).toBe(1));
      await vi.advanceTimersByTimeAsync(WAIT_FOR_RUN_MS + PRICE_STATUS_POLL_MS * 2);

      expect(
        await screen.findByText("Refresh requested; couldn’t confirm it finished."),
      ).toBeInTheDocument();
      expect(screen.queryByText("Couldn’t start a price refresh.")).toBeNull();
      expect(holdingsInvalidations(spy)).toBeGreaterThan(0);
    });

    it("stops waiting and invalidates anyway when no new run shows up", async () => {
      const seen = serve([mockPriceStatus]);
      const { queryClient } = renderWithProviders(<RefreshPricesButton />);
      await screen.findByText(/^Prices updated /);
      const spy = vi.spyOn(queryClient, "invalidateQueries");

      fireEvent.click(refreshButton());
      await waitFor(() => expect(seen.posts).toBe(1));

      await vi.advanceTimersByTimeAsync(WAIT_FOR_RUN_MS - PRICE_STATUS_POLL_MS);
      expect(holdingsInvalidations(spy)).toBe(0);

      await vi.advanceTimersByTimeAsync(PRICE_STATUS_POLL_MS * 2);
      await waitFor(() => expect(holdingsInvalidations(spy)).toBeGreaterThan(0));
    });
  });
});
