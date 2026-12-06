import { http, HttpResponse } from "msw";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { CashflowBar } from "./cashflow-bar";
import { renderWithProviders, waitFor } from "@/tests/helpers/test-utils";
import { server } from "@/tests/mocks/server";

const mockBuckets = [
  {
    period: "2026-01",
    income_paise: 15000000,
    expense_paise: -6000000,
    net_paise: 9000000,
  },
  {
    period: "2026-02",
    income_paise: 16000000,
    expense_paise: -7000000,
    net_paise: 9000000,
  },
];

describe("CashflowBar privacy masking", () => {
  beforeEach(() => {
    vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockReturnValue(600);
    vi.spyOn(HTMLElement.prototype, "clientHeight", "get").mockReturnValue(260);
    server.use(
      http.get("*/api/v1/dashboards/cashflow-by-period", () =>
        HttpResponse.json({
          bucket: "month",
          start: "2026-01-01",
          end: "2026-12-31",
          buckets: mockBuckets,
        }),
      ),
    );
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("masks YAxis ticks with •••• when hidden = true", async () => {
    const { container } = renderWithProviders(<CashflowBar year={2026} />, {
      initialBalanceHidden: true,
    });

    await waitFor(() => {
      const ticks = container.querySelectorAll(
        ".recharts-yAxis-tick-labels .recharts-cartesian-axis-tick-value",
      );
      expect(ticks.length).toBeGreaterThan(0);
    });

    const chart = container.querySelector('[data-slot="chart"]');
    expect(chart?.className).toContain("blur-sm");
    expect(chart?.className).toContain("pointer-events-none");

    const yTickTexts = Array.from(
      container.querySelectorAll(
        ".recharts-yAxis-tick-labels .recharts-cartesian-axis-tick-value",
      ),
    ).map((el) => el.textContent ?? "");

    expect(yTickTexts.length).toBeGreaterThan(0);
    expect(yTickTexts.every((t) => t === "••••")).toBe(true);
    expect(yTickTexts.some((t) => t.includes("₹"))).toBe(false);
  });

  it("renders formatted INR YAxis ticks when hidden = false", async () => {
    const { container } = renderWithProviders(<CashflowBar year={2026} />, {
      initialBalanceHidden: false,
    });

    await waitFor(() => {
      const ticks = container.querySelectorAll(
        ".recharts-yAxis-tick-labels .recharts-cartesian-axis-tick-value",
      );
      expect(ticks.length).toBeGreaterThan(0);
    });

    const yTickTexts = Array.from(
      container.querySelectorAll(
        ".recharts-yAxis-tick-labels .recharts-cartesian-axis-tick-value",
      ),
    ).map((el) => el.textContent ?? "");

    expect(yTickTexts.length).toBeGreaterThan(0);
    expect(yTickTexts.some((t) => t.includes("₹"))).toBe(true);
    expect(yTickTexts.some((t) => t === "••••")).toBe(false);
  });
});
