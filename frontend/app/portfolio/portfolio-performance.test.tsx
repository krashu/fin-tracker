import { http, HttpResponse } from "msw";
import { describe, expect, it } from "vitest";
import { PortfolioPerformance } from "./portfolio-performance";
import type { PortfolioPerformanceResponse } from "@/lib/api/client";
import { renderWithProviders, screen } from "@/tests/helpers/test-utils";
import { server } from "@/tests/mocks/server";

const perf: PortfolioPerformanceResponse = {
  benchmark_id: 1,
  benchmark_name: "Nifty 50 index fund",
  is_fund_post_ter: true,
  portfolio_xirr: 0.12,
  benchmark_xirr: 0.1,
  alpha: 0.02,
  portfolio_value_paise: 1_200_000,
  benchmark_value_paise: 1_100_000,
  value_gap_paise: -100_000,
  partial: false,
  benchmark_cache_stale: false,
  is_multi_asset: false,
  nav_staleness_days: null,
  trade_priced_count: 0,
  fx_staleness_days: null,
  fx_unavailable_count: 0,
  benchmark_unavailable_reason: null,
};

function serve(over: Partial<PortfolioPerformanceResponse>) {
  server.use(
    http.get("*/api/v1/benchmarks", () => HttpResponse.json([])),
    http.get("*/api/v1/portfolio/performance", () =>
      HttpResponse.json({ ...perf, ...over }),
    ),
  );
}

describe("PortfolioPerformance (app/portfolio/portfolio-performance.tsx)", () => {
  it("points a benchmark with no history at the price sync, not at a removed refresh", async () => {
    serve({
      benchmark_xirr: null,
      alpha: null,
      benchmark_unavailable_reason: "no_benchmark_data",
    });
    renderWithProviders(<PortfolioPerformance />);

    expect(
      await screen.findByText(
        "This benchmark's history arrives with the next price sync, or press Refresh prices.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/benchmark refresh/)).toBeNull();
  });

  it("says trade-priced holdings are valued at their last trade price", async () => {
    serve({ trade_priced_count: 2 });
    renderWithProviders(<PortfolioPerformance />);

    expect(
      await screen.findByText(/2 holdings are valued at their last trade price/),
    ).toBeInTheDocument();
  });

  it("adds no trade-price note when every holding has a market price", async () => {
    serve({});
    renderWithProviders(<PortfolioPerformance />);

    await screen.findByText("Your XIRR");
    expect(screen.queryByText(/last trade price/)).toBeNull();
  });
});
