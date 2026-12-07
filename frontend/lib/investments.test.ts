import { describe, expect, it } from "vitest";
import type { InstrumentRead } from "@/lib/api/client";
import {
  ACCOUNT_TYPE_BADGE_LABELS,
  ASSET_CLASS_LABELS,
  ENTRY_MODE_LABELS,
  ENTRY_MODES,
  EXCHANGE_LABELS,
  INVESTMENT_TYPE_LABELS,
  MANUAL_ENTRY_TYPES,
  ROLLING_PERIODS,
  STALENESS_WARN_DAYS,
  computeOneDayChange,
  filterPointsByPeriod,
  formatBenchmarkLabel,
  getScopeAssetNotes,
  instrumentLabel,
  rebaseTimeseriesPoints,
} from "@/lib/investments";

describe("investments metadata & constants", () => {
  it("defines staleness threshold matching backend (4 calendar days)", () => {
    expect(STALENESS_WARN_DAYS).toBe(4);
  });

  it("formats instrument labels consistently", () => {
    const inst: InstrumentRead = {
      id: 1,
      symbol: "HDFCBANK",
      name: "HDFC Bank Ltd",
      asset_class: "indian_equity",
      exchange: "NSE",
      currency: "INR",
      pricing_mode: "market",
      isin: null,
      current_nav: null,
      nav_updated_at: null,
      archived_at: null,
    };
    expect(instrumentLabel(inst)).toBe("HDFCBANK — HDFC Bank Ltd");
  });

  it("distinguishes manual entry types from system/CAS types", () => {
    expect(MANUAL_ENTRY_TYPES).toEqual([
      "buy",
      "sip",
      "sell",
      "dividend",
      "bonus",
    ]);

    // Split and switch_in/switch_out are CAS-era only
    expect(MANUAL_ENTRY_TYPES).not.toContain("split");
    expect(MANUAL_ENTRY_TYPES).not.toContain("switch_in");
    expect(MANUAL_ENTRY_TYPES).not.toContain("switch_out");
  });

  it("includes reinvestment in entry modes with specialized label", () => {
    expect(ENTRY_MODES).toContain("reinvestment");
    expect(ENTRY_MODE_LABELS.reinvestment).toBe("IDCW reinvestment");
  });

  it("has complete mapping for exchanges and asset classes", () => {
    expect(EXCHANGE_LABELS.NSE).toBe("NSE");
    expect(EXCHANGE_LABELS.MFCentral).toBe("MF Central");
    expect(ASSET_CLASS_LABELS.indian_mf).toBe("Indian MF");
    expect(INVESTMENT_TYPE_LABELS.dividend).toBe("Dividend");
  });

  it("rebases timeseries points to percentage return correctly", () => {
    const points = [
      {
        date: "2026-01-01",
        portfolio_value_paise: 10000000,
        invested_capital_paise: 9000000,
        twr_index_micros: 1000000, // base 100
        benchmark_value_paise: 10000000,
        daily_return: 0.0,
        net_cashflow_paise: 0,
        is_invested: true,
      },
      {
        date: "2026-01-02",
        portfolio_value_paise: 10500000,
        invested_capital_paise: 9000000,
        twr_index_micros: 1050000, // +5%
        benchmark_value_paise: 10200000, // +2%
        daily_return: 0.05,
        net_cashflow_paise: 0,
        is_invested: true,
      },
    ];

    const rebased = rebaseTimeseriesPoints(points, "pct");
    expect(rebased).toHaveLength(2);
    expect(rebased[0].portfolioReturn).toBe(0);
    expect(rebased[0].benchmarkReturn).toBe(0);
    expect(rebased[1].portfolioReturn).toBe(5);
    expect(rebased[1].benchmarkReturn).toBe(2);
  });

  it("rebases timeseries points to base 100 index correctly", () => {
    const points = [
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
        date: "2026-01-02",
        portfolio_value_paise: 11000000,
        invested_capital_paise: 9000000,
        twr_index_micros: 1100000,
        benchmark_value_paise: 10500000,
        daily_return: 0.1,
        net_cashflow_paise: 0,
        is_invested: true,
      },
    ];

    const rebased = rebaseTimeseriesPoints(points, "base100");
    expect(rebased[0].portfolioReturn).toBe(100);
    expect(rebased[0].benchmarkReturn).toBe(100);
    expect(rebased[1].portfolioReturn).toBe(110);
    expect(rebased[1].benchmarkReturn).toBe(105);
  });

  it("filters points by period matching period start_date", () => {
    const points = [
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
        portfolio_value_paise: 10200000,
        invested_capital_paise: 9000000,
        twr_index_micros: 1020000,
        benchmark_value_paise: 10100000,
        daily_return: 0.02,
        net_cashflow_paise: 0,
        is_invested: true,
      },
      {
        date: "2026-02-01",
        portfolio_value_paise: 10500000,
        invested_capital_paise: 9000000,
        twr_index_micros: 1050000,
        benchmark_value_paise: 10300000,
        daily_return: 0.03,
        net_cashflow_paise: 0,
        is_invested: true,
      },
    ];

    const periods = [
      {
        period: "1M",
        start_date: "2026-01-15",
        end_date: "2026-02-01",
        twr_pct: 0.03,
        twr_annualized: null,
        xirr: 0.1,
        benchmark_xirr: 0.08,
        alpha: 0.02,
        max_drawdown: 0,
        volatility_annualized: 0.1,
        active_days: 17,
      },
    ];

    const filtered = filterPointsByPeriod(points, "1M", periods);
    expect(filtered).toHaveLength(2);
    expect(filtered[0].date).toBe("2026-01-15");
    expect(filtered[1].date).toBe("2026-02-01");

    const allFiltered = filterPointsByPeriod(points, "all", periods);
    expect(allFiltered).toHaveLength(3);
  });

  it("rebases sub-period against an anchor point strictly before start date", () => {
    const anchorPoint = {
      date: "2026-01-01",
      portfolio_value_paise: 10000000,
      invested_capital_paise: 9000000,
      twr_index_micros: 1000000,
      benchmark_value_paise: 10000000,
      daily_return: 0.0,
      net_cashflow_paise: 0,
      is_invested: true,
    };

    const windowPoints = [
      {
        date: "2026-01-15",
        portfolio_value_paise: 10500000,
        invested_capital_paise: 9000000,
        twr_index_micros: 1050000,
        benchmark_value_paise: 10200000,
        daily_return: 0.05,
        net_cashflow_paise: 0,
        is_invested: true,
      },
      {
        date: "2026-02-01",
        portfolio_value_paise: 10800000,
        invested_capital_paise: 9000000,
        twr_index_micros: 1080000,
        benchmark_value_paise: 10400000,
        daily_return: 0.03,
        net_cashflow_paise: 0,
        is_invested: true,
      },
    ];

    const rebased = rebaseTimeseriesPoints(windowPoints, "pct", anchorPoint);
    // Anchor point prepended with 0.0%
    expect(rebased).toHaveLength(3);
    expect(rebased[0].date).toBe("2026-01-01");
    expect(rebased[0].portfolioReturn).toBe(0);
    expect(rebased[0].benchmarkReturn).toBe(0);

    // Relative to anchor: 1050000 / 1000000 - 1 = +5%, 10200000 / 10000000 - 1 = +2%
    expect(rebased[1].date).toBe("2026-01-15");
    expect(rebased[1].portfolioReturn).toBe(5);
    expect(rebased[1].benchmarkReturn).toBe(2);

    // Relative to anchor: 1080000 / 1000000 - 1 = +8%, 10400000 / 10000000 - 1 = +4%
    expect(rebased[2].date).toBe("2026-02-01");
    expect(rebased[2].portfolioReturn).toBe(8);
    expect(rebased[2].benchmarkReturn).toBe(4);
  });

  it("includes FYTD in rolling periods and filters FYTD to April 1 of Indian financial year", () => {
    expect(ROLLING_PERIODS).toContain("FYTD");
    const pts = [
      {
        date: "2026-03-31",
        portfolio_value_paise: 100000,
        invested_capital_paise: 100000,
        twr_index_micros: 1000000,
        benchmark_value_paise: 100000,
        daily_return: 0,
        net_cashflow_paise: 0,
        is_invested: true,
      },
      {
        date: "2026-04-01",
        portfolio_value_paise: 101000,
        invested_capital_paise: 100000,
        twr_index_micros: 1010000,
        benchmark_value_paise: 101000,
        daily_return: 0.01,
        net_cashflow_paise: 0,
        is_invested: true,
      },
      {
        date: "2026-11-29",
        portfolio_value_paise: 110000,
        invested_capital_paise: 100000,
        twr_index_micros: 1100000,
        benchmark_value_paise: 105000,
        daily_return: 0.02,
        net_cashflow_paise: 0,
        is_invested: true,
      },
    ];
    const fytdPts = filterPointsByPeriod(pts, "FYTD");
    expect(fytdPts.map((p) => p.date)).toEqual(["2026-04-01", "2026-11-29"]);

    // Jan-Mar falls into previous April 1
    const janMarPts = [
      { ...pts[0], date: "2025-03-31" },
      { ...pts[1], date: "2025-04-01" },
      { ...pts[2], date: "2026-02-15" },
    ];
    expect(filterPointsByPeriod(janMarPts, "FYTD").map((p) => p.date)).toEqual([
      "2025-04-01",
      "2026-02-15",
    ]);
  });

  it("maps account type badges including bank_fd and formats benchmark TRI label", () => {
    expect(ACCOUNT_TYPE_BADGE_LABELS.bank_fd).toBe("FD");
    expect(ACCOUNT_TYPE_BADGE_LABELS.nps).toBe("NPS");
    expect(ACCOUNT_TYPE_BADGE_LABELS.manual).toBe("Manual");
    expect(formatBenchmarkLabel("Nifty 50")).toBe("Nifty 50 TRI");
    expect(formatBenchmarkLabel("Nifty 50 TRI")).toBe("Nifty 50 TRI");
    expect(formatBenchmarkLabel("Benchmark")).toBe("Benchmark");
  });

  it("computes cashflow-stripped 1D P&L on SIP and redemption days", () => {
    // Single point -> null
    expect(
      computeOneDayChange([
        {
          date: "2026-01-01",
          portfolio_value_paise: 1000000,
          invested_capital_paise: 1000000,
          twr_index_micros: 1000000,
          benchmark_value_paise: 1000000,
          daily_return: 0,
          net_cashflow_paise: 1000000,
          is_invested: true,
        },
      ]),
    ).toBeNull();

    // SIP day: V_prev = ₹1,00,000, NetInv_prev = ₹90,000.
    // SIP of ₹10,000 + ₹500 market gain -> V_curr = ₹1,10,500, NetInv_curr = ₹1,00,000.
    const sipDay = computeOneDayChange([
      {
        date: "2026-01-01",
        portfolio_value_paise: 10000000,
        invested_capital_paise: 9000000,
        twr_index_micros: 1000000,
        benchmark_value_paise: 10000000,
        daily_return: 0,
        net_cashflow_paise: 0,
        is_invested: true,
      },
      {
        date: "2026-01-02",
        portfolio_value_paise: 11050000,
        invested_capital_paise: 10000000,
        twr_index_micros: 1004545,
        benchmark_value_paise: 11000000,
        daily_return: 0.004545,
        net_cashflow_paise: 1000000,
        is_invested: true,
      },
    ]);
    expect(sipDay).not.toBeNull();
    expect(sipDay?.changePaise).toBe(50000); // +₹500.00 market gain, not +₹10,500
    expect(sipDay?.changePct).toBeCloseTo(50000 / 11000000, 6);

    // Redemption day: V_prev = ₹5,00,000, NetInv_prev = ₹4,00,000.
    // Redeemed ₹98,500 + market gained ₹1,000 -> V_curr = ₹4,02,500, NetInv_curr = ₹3,01,500.
    const redeemDay = computeOneDayChange([
      {
        date: "2026-01-01",
        portfolio_value_paise: 50000000,
        invested_capital_paise: 40000000,
        twr_index_micros: 1000000,
        benchmark_value_paise: 50000000,
        daily_return: 0,
        net_cashflow_paise: 0,
        is_invested: true,
      },
      {
        date: "2026-01-02",
        portfolio_value_paise: 40250000,
        invested_capital_paise: 30150000,
        twr_index_micros: 1002000,
        benchmark_value_paise: 40150000,
        daily_return: 0.002,
        net_cashflow_paise: -9850000,
        is_invested: true,
      },
    ]);
    expect(redeemDay?.changePaise).toBe(100000); // +₹1,000.00, not -₹97,500
    expect(redeemDay?.changePct).toBeCloseTo(100000 / 50000000, 6);
  });

  it("produces honest scope asset-class notes", () => {
    expect(getScopeAssetNotes(["indian_mf", "indian_equity"], "Nifty 50 TRI")).toEqual([]);
    expect(getScopeAssetNotes(["indian_equity", "fd", "us_equity"], "Nifty 50 TRI")[0]).toMatch(
      /Multi-asset scope.*Nifty 50 TRI/,
    );
    expect(getScopeAssetNotes(["us_equity", "us_etf"], "Nifty 50 TRI")[0]).toMatch(
      /USD holdings converted to INR/,
    );
    expect(getScopeAssetNotes(["fd"], "Nifty 50 TRI")[0]).toMatch(
      /Non-equity \/ fixed-income scope/,
    );
  });
});
