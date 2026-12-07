import { http, HttpResponse } from "msw";
import { describe, expect, it, vi } from "vitest";
import { InvestmentAddControls } from "./add-transaction";
import type { InstrumentRead } from "@/lib/api/client";
import { PRICE_STATUS_KEY } from "@/lib/queries/prices";
import { renderWithProviders, screen, waitFor } from "@/tests/helpers/test-utils";
import { server } from "@/tests/mocks/server";

const fund: InstrumentRead = {
  id: 7,
  symbol: "NEWFUND",
  name: "A new fund",
  asset_class: "indian_mf",
  currency: "INR",
  exchange: "MFCentral",
  pricing_mode: "market",
  isin: null,
  current_nav: null,
  nav_updated_at: null,
  archived_at: null,
};

function priceStatusInvalidations(spy: { mock: { calls: unknown[][] } }) {
  return spy.mock.calls.filter(
    ([f]) =>
      JSON.stringify((f as { queryKey?: unknown })?.queryKey) ===
      JSON.stringify(PRICE_STATUS_KEY),
  ).length;
}

describe("InvestmentAddControls (app/investments/add-transaction.tsx)", () => {
  it("re-reads the price status after a save, so the run the backend nudges is observed", async () => {
    server.use(
      http.get("*/api/v1/instruments", () => HttpResponse.json([fund])),
      http.post("*/api/v1/investment-transactions", () =>
        HttpResponse.json({ id: 1 }, { status: 201 }),
      ),
    );
    const { user, queryClient } = renderWithProviders(<InvestmentAddControls />);
    const spy = vi.spyOn(queryClient, "invalidateQueries");

    await user.click(screen.getByRole("button", { name: "Add transaction" }));
    await user.click(screen.getByRole("button", { name: /Select an instrument/ }));
    await user.click(await screen.findByRole("menuitem", { name: /NEWFUND/ }));
    await user.type(screen.getByLabelText("Units"), "10");
    await user.type(screen.getByLabelText(/^Price \/ unit/), "100");
    await user.type(screen.getByLabelText(/^Amount/), "1000");
    await user.click(screen.getByRole("button", { name: "Add" }));

    await waitFor(() => expect(priceStatusInvalidations(spy)).toBeGreaterThan(0));
  });
});
