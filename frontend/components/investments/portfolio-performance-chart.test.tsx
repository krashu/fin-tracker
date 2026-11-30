import { describe, expect, it } from "vitest";
import { PortfolioPerformanceChart } from "./portfolio-performance-chart";
import { renderWithProviders, screen } from "@/tests/helpers/test-utils";
import type {
  PortfolioTimeseriesPoint,
  PeriodPerformance,
} from "@/lib/api/portfolio-timeseries";

const mockPoints: PortfolioTimeseriesPoint[] = [
  {
    date: "2026-01-01",
    portfolio_value_paise: 10000000,
    invested_capital_paise: 9000000,
    twr_index_micros: 1000000,
    benchmark_value_paise: 10000000,
    daily_return: 0.0,
    net_cashflow_paise: 0,
    is_invested: true,
  },
  {
    date: "2026-01-15",
    portfolio_value_paise: 10500000,
    invested_capital_paise: 9000000,
    twr_index_micros: 1050000,
    benchmark_value_paise: 10200000,
    daily_return: 0.05,
    net_cashflow_paise: 0,
    is_invested: false, // dormant liquidation gap
  },
  {
    date: "2026-02-01",
    portfolio_value_paise: 11000000,
    invested_capital_paise: 9000000,
    twr_index_micros: 1100000,
    benchmark_value_paise: 10400000,
    daily_return: 0.04,
    net_cashflow_paise: 0,
    is_invested: true,
  },
];

const mockPeriods: PeriodPerformance[] = [
  {
    period: "1M",
    start_date: "2026-01-01",
    end_date: "2026-02-01",
    twr_pct: 0.1,
    twr_annualized: null,
    xirr: 0.15,
    benchmark_xirr: 0.08,
    alpha: 0.07,
    max_drawdown: -0.02,
    volatility_annualized: 0.12,
    active_days: 31,
  },
];

describe("PortfolioPerformanceChart", () => {
  it("renders performance chart header, 2dp TWR badge, mode toggle, and 2-item bottom legend", () => {
    renderWithProviders(
      <PortfolioPerformanceChart
        points={mockPoints}
        periods={mockPeriods}
        benchmarkName="Nifty 50"
        selectedPeriod="1M"
      />,
      { initialBalanceHidden: false },
    );

    expect(
      screen.getByText("Performance (TWR vs. Benchmark)"),
    ).toBeInTheDocument();
    expect(screen.getByText("+10.00%")).toBeInTheDocument(); // 1M badge in 2dp

    // 2-item bottom legend
    expect(screen.getByText("Portfolio")).toBeInTheDocument();
    expect(screen.getByText("Nifty 50 TRI")).toBeInTheDocument();

    // Mode toggle buttons
    expect(
      screen.getByRole("button", { name: "% Return" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Base 100" }),
    ).toBeInTheDocument();
  });

  it("renders dormant interval notice when dormant gap exists", () => {
    renderWithProviders(
      <PortfolioPerformanceChart
        points={mockPoints}
        periods={mockPeriods}
        benchmarkName="Nifty 50"
        selectedPeriod="all"
      />,
    );

    expect(
      screen.getByText(/Shaded zones indicate dormant periods/),
    ).toBeInTheDocument();
  });

  it("handles empty points state cleanly", () => {
    renderWithProviders(
      <PortfolioPerformanceChart
        points={[]}
        periods={[]}
        benchmarkName="Nifty 50"
        selectedPeriod="all"
      />,
    );

    expect(
      screen.getByText("No timeseries points recorded for this period."),
    ).toBeInTheDocument();
  });
});
