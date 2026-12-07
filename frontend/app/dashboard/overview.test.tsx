import { http, HttpResponse } from "msw";
import { beforeEach, describe, expect, it } from "vitest";
import { Overview } from "./overview";
import { renderWithProviders, screen } from "@/tests/helpers/test-utils";
import { mockCategories, mockTransactions } from "@/tests/mocks/handlers";
import { server } from "@/tests/mocks/server";
import type { HoldingRead } from "@/lib/api/client";

const baseHolding: HoldingRead = {
  instrument_id: 1,
  symbol: "INFY",
  name: "Infosys Ltd",
  asset_class: "indian_equity",
  currency: "INR",
  net_units: "10",
  avg_cost_native: "1500.00",
  invested_native_paise: 1500000,
  current_nav: "1500.00",
  current_value_native_paise: 1500000,
  unrealized_pnl_native_paise: 0,
  invested_inr_paise: 1500000,
  current_value_inr_paise: 1500000,
  unrealized_pnl_inr_paise: 0,
  price_pnl_inr_paise: 0,
  fx_pnl_inr_paise: 0,
  nav_staleness_days: null,
  price_source: "trade",
  price_as_of: "2026-05-01",
  pricing_mode: "manual",
  supports_price_feed: false,
  account_id: null,
};

const unvaluedHolding: HoldingRead = {
  ...baseHolding,
  instrument_id: 2,
  symbol: "NOPRICE",
  current_nav: null,
  current_value_native_paise: null,
  unrealized_pnl_native_paise: null,
  current_value_inr_paise: null,
  unrealized_pnl_inr_paise: null,
  price_pnl_inr_paise: null,
  fx_pnl_inr_paise: null,
  price_source: null,
  price_as_of: null,
};

function useHoldings(holdings: HoldingRead[]) {
  server.use(
    http.get("*/api/v1/holdings", () => HttpResponse.json({ holdings })),
  );
}

describe("Overview portfolio card", () => {
  it("counts a trade-priced holding as valued, not as unpriced", async () => {
    useHoldings([baseHolding]);
    renderWithProviders(<Overview />);

    expect(
      await screen.findByText(/1 holding · 1 at last trade price/),
    ).toBeInTheDocument();
    expect(screen.queryByText(/unpriced/)).not.toBeInTheDocument();
  });

  it("shows a holding with no price source as unpriced and left out", async () => {
    useHoldings([baseHolding, unvaluedHolding]);
    renderWithProviders(<Overview />);

    expect(
      await screen.findByText(
        /1 holding · 1 at last trade price · 1 unpriced \(left out\)/,
      ),
    ).toBeInTheDocument();
  });
});

describe("Overview RecentActivity privacy masking", () => {
  beforeEach(() => {
    server.use(
      http.get("*/api/v1/dashboards/available-years", () =>
        HttpResponse.json({ years: [2026] }),
      ),
      http.get("*/api/v1/dashboards/overview", () =>
        HttpResponse.json({
          period: "2026",
          net_worth_paise: 50000000,
          portfolio_value_paise: 30000000,
          fx_unavailable_count: 0,
          income_paise: 20000000,
          expense_paise: -700000,
          net_paise: 19300000,
          accounts: [
            {
              account_id: 1,
              name: "HDFC Salary",
              type: "bank",
              currency: "INR",
              balance_paise: 20000000,
              spend_ytd_paise: null,
              gross_spend_ytd_paise: null,
              refund_ytd_paise: null,
              cashback_ytd_paise: null,
              archived: false,
            },
          ],
          gross_spend_paise: 700000,
          fronted_peer_entries_paise: 0,
          net_personal_spend_paise: 700000,
          fronted_card_usage_paise: 0,
          peer_receivables_paise: 0,
          peer_payables_paise: 0,
          excluded_income_paise: 0,
          excluded_spend_paise: 0,
          trailing_12m_avg_paise: 600000,
          monthly_baseline_paise: 600000,
        }),
      ),
      http.get("*/api/v1/transactions", () => HttpResponse.json(mockTransactions)),
      http.get("*/api/v1/holdings", () =>
        HttpResponse.json({ holdings: [], total_current_value_inr_paise: 0 }),
      ),
      http.get("*/api/v1/categories", () => HttpResponse.json(mockCategories)),
      http.get("*/api/v1/net-worth/summary", () =>
        HttpResponse.json({
          as_of: "2026-12-06",
          net_worth_paise: 50000000,
          assets_paise: 50000000,
          liabilities_paise: 0,
          delta_30d_paise: 0,
          delta_30d_pct: 0,
          delta_1y_paise: 0,
          delta_1y_pct: 0,
          breakdown: {
            bank_cash_paise: 20000000,
            indian_equity_paise: 30000000,
            indian_mf_paise: 0,
            us_equity_paise: 0,
            debt_fd_paise: 0,
            gold_paise: 0,
            peer_receivables_paise: 0,
            peer_payables_paise: 0,
          },
        }),
      ),
      http.get("*/api/v1/net-worth/timeline", () =>
        HttpResponse.json({
          range: "1Y",
          interval: "monthly",
          start_date: "2026-01-01",
          end_date: "2026-12-06",
          points: [],
        }),
      ),
      http.get("*/api/v1/imports/pending", () => HttpResponse.json([])),
      http.get("*/api/v1/dashboards/period-totals", () =>
        HttpResponse.json({ expense_paise: -700000, income_paise: 20000000 }),
      ),
      http.get("*/api/v1/dashboards/spend-by-period", () =>
        HttpResponse.json({
          bucket: "week",
          start: "2026-09-01",
          end: "2026-12-06",
          buckets: [
            { period: "2026-W48", total_paise: -300000 },
            { period: "2026-W49", total_paise: -400000 },
          ],
          label_id: null,
        }),
      ),
      http.get("*/api/v1/friends/summary", () =>
        HttpResponse.json({
          total_receivable_paise: 0,
          total_payable_paise: 0,
          net_balance_paise: 0,
          active_contacts_count: 0,
        }),
      ),
    );
  });

  it("keeps \"14w velocity\" text label unblurred while <Sparkline> blurs when hidden = true", async () => {
    renderWithProviders(<Overview />, { initialBalanceHidden: true });

    const label = await screen.findByText("14w velocity");
    const sparkline = screen.getByLabelText("Last 14 weeks of spending");

    expect(label.closest('[class*="blur-"]')).toBeNull();
    expect(sparkline.closest('[class*="blur-"]')).not.toBeNull();
  });

  it("does not blur \"14w velocity\" or <Sparkline> when hidden = false", async () => {
    renderWithProviders(<Overview />, { initialBalanceHidden: false });

    const label = await screen.findByText("14w velocity");
    const sparkline = screen.getByLabelText("Last 14 weeks of spending");

    expect(label.closest('[class*="blur-"]')).toBeNull();
    expect(sparkline.closest('[class*="blur-"]')).toBeNull();
  });
});
