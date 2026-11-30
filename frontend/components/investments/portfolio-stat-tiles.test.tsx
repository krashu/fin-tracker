import { describe, expect, it } from "vitest";
import { PortfolioStatTiles } from "./portfolio-stat-tiles";
import { renderWithProviders, screen } from "@/tests/helpers/test-utils";
import type {
  PortfolioTimeseriesPoint,
  PeriodPerformance,
} from "@/lib/api/portfolio-timeseries";

const mockPoints: PortfolioTimeseriesPoint[] = [
  {
    date: "2025-01-01",
    portfolio_value_paise: 10000000, // ₹1,00,000.00
    invested_capital_paise: 9000000, // ₹90,000.00
    twr_index_micros: 1000000,
    benchmark_value_paise: 10000000,
    daily_return: 0.0,
    net_cashflow_paise: 9000000,
    is_invested: true,
  },
  {
    date: "2026-01-01",
    portfolio_value_paise: 12000000, // ₹1,20,000.00
    invested_capital_paise: 10000000, // ₹1,00,000.00 (Net Gain: +₹20,000.00, +20.00%; 1D P&L = +₹10,000.00, +9.09%)
    twr_index_micros: 1200000,
    benchmark_value_paise: 11000000,
    daily_return: 0.0909,
    net_cashflow_paise: 1000000,
    is_invested: true,
  },
];

const mockPeriods: PeriodPerformance[] = [
  {
    period: "1Y",
    start_date: "2025-01-01",
    end_date: "2026-01-01",
    twr_pct: 0.2, // +20.00%
    twr_annualized: 0.2, // +20.00% p.a.
    xirr: 0.22, // +22.00%
    benchmark_xirr: 0.15, // +15.00%
    alpha: 0.07, // +7.00%
    max_drawdown: -0.05, // -5.00%
    volatility_annualized: 0.14, // 14.00%
    active_days: 365,
  },
];

describe("PortfolioStatTiles", () => {
  it("renders Hero KPI strip with Invested beside Current Value, cashflow-stripped 1D P&L, XIRR hero, TWR secondary, and disclosures", () => {
    renderWithProviders(
      <PortfolioStatTiles
        points={mockPoints}
        periods={mockPeriods}
        selectedPeriod="1Y"
        benchmarkName="Nifty 50"
        assetClasses={["indian_equity", "fd", "us_equity"]}
      />,
      { initialBalanceHidden: false },
    );

    // 1. Current Value & Invested side-by-side + Net Gain (2dp)
    expect(screen.getByText("Current Value")).toBeInTheDocument();
    expect(screen.getByText("Invested")).toBeInTheDocument();
    expect(screen.getByText("₹1,20,000.00")).toBeInTheDocument();
    expect(screen.getByText("₹1,00,000.00")).toBeInTheDocument();
    expect(screen.getByText("+₹20,000.00")).toBeInTheDocument();
    expect(screen.getByText("(+20.00%)")).toBeInTheDocument();

    // 2. Today's P&L (1D Change) stripped of ₹10k inflow: (120k - 100k) - (100k - 90k) = +₹10k
    expect(screen.getByText("Today's P&L (1D)")).toBeInTheDocument();
    expect(screen.getByText("+₹10,000.00")).toBeInTheDocument();
    expect(screen.getByText("(+9.09%)")).toBeInTheDocument();

    // 3. Hero XIRR & spelled-out Alpha + TWR tucked as secondary
    expect(screen.getByText("XIRR (1Y)")).toBeInTheDocument();
    expect(screen.getByText("+22.00%")).toBeInTheDocument();
    expect(screen.getByText("Nifty 50 TRI:")).toBeInTheDocument();
    expect(screen.getByText("+15.00%")).toBeInTheDocument();
    expect(screen.getByText("Alpha:")).toBeInTheDocument();
    expect(screen.getByText("+7.00%")).toBeInTheDocument();
    expect(screen.getByText("TWR:")).toBeInTheDocument();
    expect(screen.getByText("+20.00%")).toBeInTheDocument();

    // 4. Risk Metrics (2dp)
    expect(screen.getByText("Max Drawdown")).toBeInTheDocument();
    expect(screen.getByText("-5.00%")).toBeInTheDocument();
    expect(screen.getByText("Ann. Volatility: 14.00%")).toBeInTheDocument();

    // 5. Honesty & scope disclosures
    expect(
      screen.getByText(/Includes unrealized P&L \+ booked profits/),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/Multi-asset scope.*Nifty 50 TRI is a domestic equity yardstick/),
    ).toBeInTheDocument();
  });

  it("masks monetary figures under balance hidden mode while keeping ratios visible", () => {
    renderWithProviders(
      <PortfolioStatTiles
        points={mockPoints}
        periods={mockPeriods}
        selectedPeriod="1Y"
        benchmarkName="Nifty 50"
      />,
      { initialBalanceHidden: true },
    );

    expect(screen.queryByText("₹1,20,000.00")).not.toBeInTheDocument();
    expect(screen.queryByText("₹1,00,000.00")).not.toBeInTheDocument();
    expect(screen.queryByText("+₹10,000.00")).not.toBeInTheDocument();
    // Non-money ratios remain visible
    expect(screen.getByText("+22.00%")).toBeInTheDocument();
    expect(screen.getByText("+20.00%")).toBeInTheDocument();
  });

  it("handles loading or empty state cleanly with dashes", () => {
    renderWithProviders(
      <PortfolioStatTiles
        points={[]}
        periods={[]}
        selectedPeriod="1Y"
        isLoading={true}
      />,
    );

    const dashes = screen.getAllByText("—");
    expect(dashes.length).toBeGreaterThanOrEqual(4);
  });
});
