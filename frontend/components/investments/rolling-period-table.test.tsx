import { describe, expect, it, vi } from "vitest";
import { RollingPeriodTable } from "./rolling-period-table";
import { renderWithProviders, screen, userEvent } from "@/tests/helpers/test-utils";
import type { PeriodPerformance } from "@/lib/api/portfolio-timeseries";

const mockPeriods: PeriodPerformance[] = [
  {
    period: "FYTD",
    start_date: "2025-04-01",
    end_date: "2026-01-31",
    twr_pct: 0.1425,
    twr_annualized: null,
    xirr: null,
    benchmark_xirr: null,
    alpha: null,
    max_drawdown: -0.025,
    volatility_annualized: 0.1234,
    active_days: 306,
  },
  {
    period: "1M",
    start_date: "2026-01-01",
    end_date: "2026-01-31",
    twr_pct: 0.05,
    twr_annualized: null,
    xirr: 0.12,
    benchmark_xirr: 0.1,
    alpha: 0.02,
    max_drawdown: -0.01,
    volatility_annualized: 0.11,
    active_days: 31,
  },
  {
    period: "1Y",
    start_date: "2025-01-01",
    end_date: "2026-01-01",
    twr_pct: 0.25,
    twr_annualized: 0.25,
    xirr: 0.22,
    benchmark_xirr: 0.15,
    alpha: 0.07,
    max_drawdown: -0.06,
    volatility_annualized: 0.14,
    active_days: 365,
  },
];

describe("RollingPeriodTable", () => {
  it("renders table headers and period rows including FYTD with 2 decimal places", () => {
    renderWithProviders(
      <RollingPeriodTable
        periods={mockPeriods}
        selectedPeriod="1M"
        onSelectPeriod={vi.fn()}
        benchmarkName="Nifty 50"
      />,
    );

    expect(screen.getByText("Rolling Period Breakdown")).toBeInTheDocument();
    expect(screen.getByText(/vs\. Nifty 50 TRI/)).toBeInTheDocument();
    expect(screen.getByText("TWR")).toBeInTheDocument();
    expect(screen.getByText("Annualized TWR")).toBeInTheDocument();
    expect(screen.getByText("Alpha (α)")).toBeInTheDocument();
    expect(screen.getByText("Max Drawdown")).toBeInTheDocument();

    // FYTD row
    expect(screen.getByText("FYTD")).toBeInTheDocument();
    expect(screen.getByText("+14.25%")).toBeInTheDocument();
    expect(screen.getByText("-2.50%")).toBeInTheDocument();

    // Check 1M & 1Y row metrics in 2dp
    expect(screen.getByText("+5.00%")).toBeInTheDocument();
    expect(screen.getByText("+22.00%")).toBeInTheDocument();
    expect(screen.getByText("+7.00%")).toBeInTheDocument();

    // Active indicator
    expect(screen.getByText("(active)")).toBeInTheDocument();
  });

  it("calls onSelectPeriod when FYTD or another period row is clicked", async () => {
    const user = userEvent.setup();
    const handleSelectPeriod = vi.fn();

    renderWithProviders(
      <RollingPeriodTable
        periods={mockPeriods}
        selectedPeriod="1M"
        onSelectPeriod={handleSelectPeriod}
        benchmarkName="Nifty 50"
      />,
    );

    await user.click(screen.getByText("FYTD"));
    expect(handleSelectPeriod).toHaveBeenCalledWith("FYTD");

    await user.click(screen.getByText("1Y"));
    expect(handleSelectPeriod).toHaveBeenCalledWith("1Y");
  });
});
