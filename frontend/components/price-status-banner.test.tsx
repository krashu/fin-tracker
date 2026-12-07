import { http, HttpResponse } from "msw";
import { describe, expect, it } from "vitest";

import { PriceStatusBanner } from "./price-status-banner";
import type { PriceInstrumentStatus, PriceStatus } from "@/lib/api/client";
import { renderWithProviders, screen, waitFor } from "@/tests/helpers/test-utils";
import { mockPriceStatus } from "@/tests/mocks/handlers";
import { server } from "@/tests/mocks/server";

function instrument(over: Partial<PriceInstrumentStatus>): PriceInstrumentStatus {
  return {
    instrument_id: 1,
    symbol: "INF209K01YV4",
    pricing_mode: "market",
    price_key: "INF209K01YV4",
    as_of: "2026-06-19",
    error_category: null,
    dead: false,
    scheme_code: null,
    unmatched_split: null,
    ...over,
  };
}

function serve(status: PriceStatus) {
  server.use(http.get("*/api/v1/prices/status", () => HttpResponse.json(status)));
}

describe("PriceStatusBanner (components/price-status-banner.tsx)", () => {
  it("shows the TLS line", async () => {
    serve({
      ...mockPriceStatus,
      last_run: { ...mockPriceStatus.last_run!, outcome: "failed", error_categories: ["tls"] },
    });
    renderWithProviders(<PriceStatusBanner />);

    expect(
      await screen.findByText(
        "A TLS proxy is blocking price feeds. See frontend/certs/README.md.",
      ),
    ).toBeInTheDocument();
  });

  it("names the symbols behind a not_found error", async () => {
    serve({
      ...mockPriceStatus,
      last_run: { ...mockPriceStatus.last_run!, error_categories: ["not_found"] },
      instruments: [
        instrument({ symbol: "GONEFUND", error_category: "not_found" }),
        instrument({ instrument_id: 2, symbol: "FINE" }),
      ],
    });
    renderWithProviders(<PriceStatusBanner />);

    expect(await screen.findByText("No price was found for GONEFUND.")).toBeInTheDocument();
  });

  it("does not show the not_found line when none of the caller's instruments failed", async () => {
    // `last_run.error_categories` is global; another user's key may be the one that failed.
    serve({
      ...mockPriceStatus,
      last_run: { ...mockPriceStatus.last_run!, error_categories: ["not_found"] },
      instruments: [instrument({ symbol: "FINE" })],
    });
    const { container } = renderWithProviders(<PriceStatusBanner />);

    await waitFor(() => expect(container).toBeEmptyDOMElement());
  });

  it("words a rate-limit by mode: daily refresh in auto, next refresh in manual", async () => {
    const limited = {
      ...mockPriceStatus,
      last_run: { ...mockPriceStatus.last_run!, error_categories: ["rate_limited" as const] },
    };
    serve({ ...limited, mode: "manual", next_slot_at: null });
    const { unmount } = renderWithProviders(<PriceStatusBanner />);
    expect(
      await screen.findByText(
        "A price feed is rate-limiting us; prices stay as they are until the next refresh.",
      ),
    ).toBeInTheDocument();
    unmount();

    serve(limited);
    renderWithProviders(<PriceStatusBanner />);
    expect(
      await screen.findByText(
        "A price feed is rate-limiting us; it will retry at the next daily refresh.",
      ),
    ).toBeInTheDocument();
  });

  it("shows a quiet 'Updating prices…' line while a run is going, when asked to", async () => {
    serve({ ...mockPriceStatus, running: true });
    renderWithProviders(<PriceStatusBanner showUpdating />);

    expect(await screen.findByText("Updating prices…")).toBeInTheDocument();
  });

  it("stays silent about a running sync by default, where the refresh button says it", async () => {
    let served = false;
    server.use(
      http.get("*/api/v1/prices/status", () => {
        served = true;
        return HttpResponse.json({ ...mockPriceStatus, running: true });
      }),
    );
    const { container } = renderWithProviders(<PriceStatusBanner />);

    await waitFor(() => expect(served).toBe(true));
    await waitFor(() => expect(container).toBeEmptyDOMElement());
  });

  it("lists an unmatched split", async () => {
    serve({
      ...mockPriceStatus,
      instruments: [
        instrument({ symbol: "ABC", unmatched_split: { date: "2026-05-04", ratio: 1.25 } }),
      ],
    });
    renderWithProviders(<PriceStatusBanner />);

    expect(
      await screen.findByText("ABC: a 1.25 split on 2026-05-04 is not recorded as a bonus."),
    ).toBeInTheDocument();
  });

  it("renders nothing for a clean status", async () => {
    let served = false;
    server.use(
      http.get("*/api/v1/prices/status", () => {
        served = true;
        return HttpResponse.json(mockPriceStatus);
      }),
    );
    const { container } = renderWithProviders(<PriceStatusBanner />);

    await waitFor(() => expect(served).toBe(true));
    await waitFor(() => expect(container).toBeEmptyDOMElement());
  });
});
