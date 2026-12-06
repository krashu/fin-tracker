import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { http, HttpResponse } from "msw";
import userEvent from "@testing-library/user-event";

import { server } from "@/tests/mocks/server";
import { renderWithProviders, screen, waitFor } from "@/tests/helpers/test-utils";
import { NetWorthCard } from "../net-worth-card";
import { buildWaterfallChartData, CashflowWaterfallCard } from "../cashflow-waterfall-card";

describe("NetWorthCard & CashflowWaterfallCard (frontend/components/dashboard)", () => {
  const mockSummary = {
    as_of: "2026-06-01",
    net_worth_paise: 125000000, // ₹12,50,000
    assets_paise: 130000000,
    liabilities_paise: 5000000,
    delta_30d_paise: 5000000,
    delta_30d_pct: 4.17,
    delta_1y_paise: 25000000,
    delta_1y_pct: 25.0,
    breakdown: {
      bank_cash_paise: 40000000,
      indian_equity_paise: 35000000,
      indian_mf_paise: 35000000,
      us_equity_paise: 10000000,
      debt_fd_paise: 5000000,
      gold_paise: 5000000,
      peer_receivables_paise: 0,
      peer_payables_paise: 5000000,
    },
  };

  const mockTimelinePoints = [
    {
      date: "2026-05-01",
      net_worth_paise: 120000000,
      assets_paise: 125000000,
      liabilities_paise: 5000000,
      bank_cash_paise: 40000000,
      indian_equity_paise: 33000000,
      indian_mf_paise: 34000000,
      us_equity_paise: 9000000,
      debt_fd_paise: 5000000,
      gold_paise: 4000000,
      peer_receivables_paise: 0,
      peer_payables_paise: 5000000,
    },
    {
      date: "2026-06-01",
      net_worth_paise: 125000000,
      assets_paise: 130000000,
      liabilities_paise: 5000000,
      bank_cash_paise: 40000000,
      indian_equity_paise: 35000000,
      indian_mf_paise: 35000000,
      us_equity_paise: 10000000,
      debt_fd_paise: 5000000,
      gold_paise: 5000000,
      peer_receivables_paise: 0,
      peer_payables_paise: 5000000,
    },
  ];

  it("renders headline net worth, delta badges, and period selector", async () => {
    let capturedRange = "1Y";
    server.use(
      http.get("*/api/v1/net-worth/summary", () => HttpResponse.json(mockSummary)),
      http.get("*/api/v1/net-worth/timeline", ({ request }) => {
        const url = new URL(request.url);
        capturedRange = url.searchParams.get("range") || "1Y";
        return HttpResponse.json({
          range: capturedRange,
          interval: "daily",
          start_date: "2026-05-01",
          end_date: "2026-06-01",
          points: mockTimelinePoints,
        });
      }),
    );

    renderWithProviders(<NetWorthCard />, { initialBalanceHidden: false });

    // Eyebrow and Headline value
    expect(await screen.findByText("Net Worth Timeline & Wealth Trajectory")).toBeInTheDocument();
    expect(await screen.findByText("₹12,50,000.00")).toBeInTheDocument();

    // 30d delta
    expect(await screen.findByText("+₹50,000.00")).toBeInTheDocument();
    expect(screen.getByText("(+4.17%)")).toBeInTheDocument();

    // Portfolio link
    expect(screen.getByRole("link", { name: /portfolio/i })).toHaveAttribute("href", "/portfolio");

    // Period pill selector interaction
    const sixMonthBtn = screen.getByRole("button", { name: "6M" });
    await userEvent.click(sixMonthBtn);

    await waitFor(() => {
      expect(capturedRange).toBe("6M");
    });
  });

  it("respects privacy mode balance masking (••••)", async () => {
    server.use(
      http.get("*/api/v1/net-worth/summary", () => HttpResponse.json(mockSummary)),
      http.get("*/api/v1/net-worth/timeline", () =>
        HttpResponse.json({
          range: "1Y",
          interval: "daily",
          start_date: "2026-05-01",
          end_date: "2026-06-01",
          points: mockTimelinePoints,
        }),
      ),
    );

    renderWithProviders(<NetWorthCard />, { initialBalanceHidden: true });

    expect(await screen.findByText("Net Worth Timeline & Wealth Trajectory")).toBeInTheDocument();
    // Wait for masked elements to appear once query resolves
    await waitFor(() => {
      expect(screen.getAllByText("••••").length).toBeGreaterThan(0);
    });
    // The raw headline amount should NOT be in the document
    expect(screen.queryByText("₹12,50,000.00")).not.toBeInTheDocument();
  });

  it("renders Cashflow Waterfall decomposition and allows year toggle", async () => {
    server.use(
      http.get("*/api/v1/dashboards/available-years", () =>
        HttpResponse.json({ years: [2026, 2025] }),
      ),
      http.get("*/api/v1/dashboards/cashflow-waterfall", () =>
        HttpResponse.json({
          year: 2026,
          year_type: "calendar",
          start_date: "2026-01-01",
          end_date: "2026-12-31",
          gross_income_paise: 10000000,
          total_living_expenses_paise: -4000000,
          expense_categories: [
            { category_id: 1, name: "Rent", amount_paise: -3000000, display_color: "#ef4444" },
            { category_id: 2, name: "Food", amount_paise: -1000000, display_color: "#f97316" },
          ],
          peer_net_paise: -500000,
          investment_transfers_paise: -3500000,
          net_liquid_surplus_paise: 2000000,
          steps: [
            { step_index: 1, label: "Gross Income", amount_paise: 10000000, cumulative_paise: 10000000, kind: "income", display_color: "#10b981" },
            { step_index: 2, label: "Rent", amount_paise: -3000000, cumulative_paise: 7000000, kind: "expense", display_color: "#ef4444" },
            { step_index: 3, label: "Food", amount_paise: -1000000, cumulative_paise: 6000000, kind: "expense", display_color: "#f97316" },
            { step_index: 4, label: "Peer Lending / Dues", amount_paise: -500000, cumulative_paise: 5500000, kind: "peer", display_color: "#f59e0b" },
            { step_index: 5, label: "Investment Additions", amount_paise: -3500000, cumulative_paise: 2000000, kind: "investment", display_color: "#3b82f6" },
            { step_index: 6, label: "Net Liquid Surplus", amount_paise: 2000000, cumulative_paise: 2000000, kind: "surplus", display_color: "#06b6d4" },
          ],
        }),
      ),
    );

    renderWithProviders(<CashflowWaterfallCard />, { initialBalanceHidden: false });

    expect(await screen.findByText("Cashflow Waterfall: Inflow to Wealth")).toBeInTheDocument();
    expect(await screen.findByText("₹1,00,000.00")).toBeInTheDocument(); // Income
    expect(screen.getByText("−₹40,000.00")).toBeInTheDocument(); // Living spend
    expect(screen.getByText("₹20,000.00")).toBeInTheDocument(); // Liquid surplus

    // Fiscal year toggle button exists and can be clicked
    const fyBtn = screen.getByRole("button", { name: /Fiscal \(FY\)/i });
    expect(fyBtn).toHaveAttribute("aria-pressed", "false");
    expect(screen.getByRole("button", { name: /Calendar \(CY\)/i })).toHaveAttribute("aria-pressed", "true");
    await userEvent.click(fyBtn);
    expect(fyBtn).toHaveAttribute("aria-pressed", "true");
  });

  it("renders deficit waterfall with negative surplus correctly without clamping", async () => {
    server.use(
      http.get("*/api/v1/dashboards/available-years", () =>
        HttpResponse.json({ years: [2026] }),
      ),
      http.get("*/api/v1/dashboards/cashflow-waterfall", () =>
        HttpResponse.json({
          year: 2026,
          year_type: "calendar",
          start_date: "2026-01-01",
          end_date: "2026-12-31",
          gross_income_paise: 5000000,
          total_living_expenses_paise: -7000000,
          expense_categories: [
            { category_id: 1, name: "Rent", amount_paise: -7000000, display_color: "#ef4444" },
          ],
          peer_net_paise: 0,
          investment_transfers_paise: 0,
          net_liquid_surplus_paise: -2000000,
          steps: [
            { step_index: 1, label: "Gross Income", amount_paise: 5000000, cumulative_paise: 5000000, kind: "income", display_color: "#10b981" },
            { step_index: 2, label: "Rent", amount_paise: -7000000, cumulative_paise: -2000000, kind: "expense", display_color: "#ef4444" },
            { step_index: 3, label: "Net Liquid Surplus", amount_paise: -2000000, cumulative_paise: -2000000, kind: "surplus", display_color: "#f59e0b" },
          ],
        }),
      ),
    );

    renderWithProviders(<CashflowWaterfallCard />, { initialBalanceHidden: false });

    expect(await screen.findByText("Cashflow Waterfall: Inflow to Wealth")).toBeInTheDocument();
    expect(await screen.findByText("₹50,000.00")).toBeInTheDocument();
    expect(screen.getByText("−₹70,000.00")).toBeInTheDocument();
    expect(screen.getByText("−₹20,000.00")).toBeInTheDocument();
  });

  it("keeps excluded inflow and taxes steps separate from living expense consolidation", async () => {
    const steps = [
      { step_index: 1, label: "Gross Income", amount_paise: 12000000, cumulative_paise: 12000000, kind: "income" as const, display_color: "#10b981" },
      { step_index: 2, label: "Capital Inflows & Redemptions", amount_paise: 2000000, cumulative_paise: 14000000, kind: "excluded_income" as const, display_color: "#0e9488" },
      { step_index: 3, label: "Rent", amount_paise: -2000000, cumulative_paise: 12000000, kind: "expense" as const, display_color: "#ef4444" },
      { step_index: 4, label: "Food", amount_paise: -1500000, cumulative_paise: 10500000, kind: "expense" as const, display_color: "#f97316" },
      { step_index: 5, label: "Transport", amount_paise: -1000000, cumulative_paise: 9500000, kind: "expense" as const, display_color: "#eab308" },
      { step_index: 6, label: "Shopping", amount_paise: -800000, cumulative_paise: 8700000, kind: "expense" as const, display_color: "#ec4899" },
      { step_index: 7, label: "Health", amount_paise: -500000, cumulative_paise: 8200000, kind: "expense" as const, display_color: "#6366f1" },
      { step_index: 8, label: "Entertainment", amount_paise: -200000, cumulative_paise: 8000000, kind: "expense" as const, display_color: "#8b5cf6" },
      { step_index: 9, label: "Taxes & Excluded Outflows", amount_paise: -500000, cumulative_paise: 7500000, kind: "excluded_spend" as const, display_color: "#0e9488" },
      { step_index: 10, label: "Net Liquid Surplus", amount_paise: 7500000, cumulative_paise: 7500000, kind: "surplus" as const, display_color: "#06b6d4" },
    ];
    const bars = buildWaterfallChartData(steps);
    expect(bars.map((b) => b.label)).toEqual([
      "Gross Income",
      "Capital Inflows & Redemptions",
      "Rent",
      "Food",
      "Transport",
      "Shopping",
      "Health",
      "Other Living",
      "Taxes & Excluded Outflows",
      "Net Liquid Surplus",
    ]);
    const otherLiving = bars.find((b) => b.label === "Other Living");
    expect(otherLiving?.signed_amount_paise).toBe(-200000);
    const taxes = bars.find((b) => b.label === "Taxes & Excluded Outflows");
    expect(taxes?.signed_amount_paise).toBe(-500000);

    server.use(
      http.get("*/api/v1/dashboards/available-years", () =>
        HttpResponse.json({ years: [2026] }),
      ),
      http.get("*/api/v1/dashboards/cashflow-waterfall", () =>
        HttpResponse.json({
          year: 2026,
          year_type: "calendar",
          start_date: "2026-01-01",
          end_date: "2026-12-31",
          gross_income_paise: 12000000,
          excluded_income_paise: 2000000,
          total_living_expenses_paise: -6000000,
          excluded_spend_paise: -500000,
          expense_categories: [],
          peer_net_paise: 0,
          investment_transfers_paise: 0,
          net_liquid_surplus_paise: 7500000,
          steps,
        }),
      ),
    );

    renderWithProviders(<CashflowWaterfallCard />, { initialBalanceHidden: false });

    expect(await screen.findByText("Capital Inflows:")).toBeInTheDocument();
    expect(screen.getByText("+₹20,000.00")).toBeInTheDocument();
    expect(screen.getByText("Taxes & Excluded:")).toBeInTheDocument();
    expect(screen.getByText("−₹5,000.00")).toBeInTheDocument();
  });

  it("preserves backend Top-5 plus Other Living Expenses and deduplicates by step_index", () => {
    const backendCappedSteps = [
      { step_index: 1, label: "Gross Income", amount_paise: 12000000, cumulative_paise: 12000000, kind: "income" as const, display_color: "#10b981" },
      { step_index: 2, label: "Rent", amount_paise: -2000000, cumulative_paise: 10000000, kind: "expense" as const, display_color: "#ef4444" },
      { step_index: 3, label: "Food", amount_paise: -1500000, cumulative_paise: 8500000, kind: "expense" as const, display_color: "#f97316" },
      { step_index: 4, label: "Transport", amount_paise: -1000000, cumulative_paise: 7500000, kind: "expense" as const, display_color: "#eab308" },
      { step_index: 5, label: "Shopping", amount_paise: -800000, cumulative_paise: 6700000, kind: "expense" as const, display_color: "#ec4899" },
      { step_index: 6, label: "Health", amount_paise: -300000, cumulative_paise: 6400000, kind: "expense" as const, display_color: "#6366f1" },
      { step_index: 7, label: "Other Living Expenses", amount_paise: -500000, cumulative_paise: 5900000, kind: "expense" as const, display_color: "#64748b" },
      { step_index: 8, label: "Net Liquid Surplus", amount_paise: 5900000, cumulative_paise: 5900000, kind: "surplus" as const, display_color: "#06b6d4" },
    ];
    const backendBars = buildWaterfallChartData(backendCappedSteps);
    expect(backendBars.map((b) => b.label)).toEqual([
      "Gross Income",
      "Rent",
      "Food",
      "Transport",
      "Shopping",
      "Health",
      "Other Living Expenses",
      "Net Liquid Surplus",
    ]);

    const duplicateLabelSteps = [
      { step_index: 1, label: "Gross Income", amount_paise: 10000000, cumulative_paise: 10000000, kind: "income" as const, display_color: "#10b981" },
      { step_index: 2, label: "Travel", amount_paise: -2000000, cumulative_paise: 8000000, kind: "expense" as const, display_color: "#0e97c4" },
      { step_index: 3, label: "Food", amount_paise: -1500000, cumulative_paise: 6500000, kind: "expense" as const, display_color: "#f97316" },
      { step_index: 4, label: "Rent", amount_paise: -1200000, cumulative_paise: 5300000, kind: "expense" as const, display_color: "#ef4444" },
      { step_index: 5, label: "Bills", amount_paise: -900000, cumulative_paise: 4400000, kind: "expense" as const, display_color: "#6c5cd6" },
      { step_index: 6, label: "Shopping", amount_paise: -700000, cumulative_paise: 3700000, kind: "expense" as const, display_color: "#d55181" },
      { step_index: 7, label: "Travel", amount_paise: -100000, cumulative_paise: 3600000, kind: "expense" as const, display_color: "#2a78d6" },
      { step_index: 8, label: "Net Liquid Surplus", amount_paise: 3600000, cumulative_paise: 3600000, kind: "surplus" as const, display_color: "#06b6d4" },
    ];
    const dupBars = buildWaterfallChartData(duplicateLabelSteps);
    expect(dupBars.filter((b) => b.kind === "expense")).toHaveLength(6);
    expect(dupBars.find((b) => b.label === "Other Living")?.signed_amount_paise).toBe(-100000);
  });

  it("applies blur and disables interaction on ChartContainer when privacy mode is active", async () => {
    server.use(
      http.get("*/api/v1/net-worth/summary", () => HttpResponse.json(mockSummary)),
      http.get("*/api/v1/net-worth/timeline", () =>
        HttpResponse.json({
          range: "1Y",
          interval: "daily",
          start_date: "2026-05-01",
          end_date: "2026-06-01",
          points: mockTimelinePoints,
        }),
      ),
    );

    const { container } = renderWithProviders(<NetWorthCard />, { initialBalanceHidden: true });

    await waitFor(() => {
      const chartContainer = container.querySelector('[data-slot="chart"]');
      expect(chartContainer).toBeInTheDocument();
      expect(chartContainer?.className).toContain("blur-sm");
      expect(chartContainer?.className).toContain("pointer-events-none");
    });
  });

  describe("ReferenceLine milestone label privacy masking", () => {
    beforeEach(() => {
      vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockReturnValue(600);
      vi.spyOn(HTMLElement.prototype, "clientHeight", "get").mockReturnValue(280);
    });

    afterEach(() => {
      vi.restoreAllMocks();
    });

    it("renders milestone guide labels (e.g. ₹10L) when balance is visible", async () => {
      server.use(
        http.get("*/api/v1/net-worth/summary", () => HttpResponse.json(mockSummary)),
        http.get("*/api/v1/net-worth/timeline", () =>
          HttpResponse.json({
            range: "1Y",
            interval: "daily",
            start_date: "2026-05-01",
            end_date: "2026-06-01",
            points: mockTimelinePoints,
          }),
        ),
      );

      renderWithProviders(<NetWorthCard />, { initialBalanceHidden: false });

      expect(await screen.findByText("₹10L")).toBeInTheDocument();
    });

    it("omits/masks ReferenceLine milestone labels when hidden = true", async () => {
      server.use(
        http.get("*/api/v1/net-worth/summary", () => HttpResponse.json(mockSummary)),
        http.get("*/api/v1/net-worth/timeline", () =>
          HttpResponse.json({
            range: "1Y",
            interval: "daily",
            start_date: "2026-05-01",
            end_date: "2026-06-01",
            points: mockTimelinePoints,
          }),
        ),
      );

      const { container } = renderWithProviders(<NetWorthCard />, {
        initialBalanceHidden: true,
      });

      await waitFor(() => {
        expect(container.querySelector(".recharts-surface")).toBeInTheDocument();
      });
      expect(screen.queryByText("₹10L")).not.toBeInTheDocument();
      expect(screen.queryByText("₹25L")).not.toBeInTheDocument();
    });
  });
});
