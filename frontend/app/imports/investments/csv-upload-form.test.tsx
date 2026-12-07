import { http, HttpResponse } from "msw";
import { describe, expect, it, vi } from "vitest";
import { CsvSummary, CsvUploadForm } from "./csv-upload-form";
import { renderWithProviders, screen } from "@/tests/helpers/test-utils";
import type { InvestmentCsvImportSummary } from "@/lib/api/client";
import { PRICE_STATUS_KEY } from "@/lib/queries/prices";
import { mockInvestmentAccounts } from "@/tests/mocks/handlers";
import { server } from "@/tests/mocks/server";

const summary = (
  over: Partial<InvestmentCsvImportSummary> = {},
): InvestmentCsvImportSummary => ({
  batch_id: 1,
  instruments_new: 1,
  txns_imported: 5,
  txns_skipped_dupe: 0,
  rows_rejected: 0,
  already_imported: false,
  warnings: [],
  ...over,
});

describe("CsvSummary (app/imports/investments/csv-upload-form.tsx)", () => {
  it("titles the list by warnings, not skipped rows, when rows outnumber warnings", () => {
    renderWithProviders(
      <CsvSummary
        summary={summary({ rows_rejected: 2, warnings: ["row 3: short"] })}
      />,
    );

    expect(screen.getByText(/rejected 2 rows/)).toBeInTheDocument();
    expect(screen.getByText("1 warning:")).toBeInTheDocument();
    expect(screen.queryByText(/skipped:/)).not.toBeInTheDocument();
  });

  it("pluralises the warning count", () => {
    renderWithProviders(
      <CsvSummary summary={summary({ warnings: ["a", "b", "c"] })} />,
    );

    expect(screen.getByText("3 warnings:")).toBeInTheDocument();
  });

  it("renders no warning list at zero", () => {
    renderWithProviders(<CsvSummary summary={summary()} />);

    expect(screen.queryByText(/warning/)).not.toBeInTheDocument();
  });
});

describe("CsvUploadForm currency note (B19)", () => {
  it("states the fixed-currency classes from the server's rule", async () => {
    renderWithProviders(<CsvUploadForm />);

    expect(await screen.findByText(/NPS rows in INR/)).toBeInTheDocument();
  });

  it("offers only the user's real accounts, with no unnamed default", async () => {
    renderWithProviders(<CsvUploadForm />);

    expect(
      await screen.findByRole("option", { name: "Zerodha Demat" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("option", { name: "INDmoney US" }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("option", { name: "Default account" }),
    ).not.toBeInTheDocument();
  });

  it("renders transaction file label and placeholder", () => {
    renderWithProviders(<CsvUploadForm />);

    expect(
      screen.getByText("Transaction file (CSV or Excel)"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Choose a CSV or Excel file…"),
    ).toBeInTheDocument();
  });
});

describe("CsvUploadForm account picker sends the account it shows", () => {
  const csv = new File(["date,type,symbol,units,price,amount\n"], "trades.csv", {
    type: "text/csv",
  });

  function captureImport(): { form: FormData | null } {
    const seen: { form: FormData | null } = { form: null };
    server.use(
      http.post("*/api/v1/imports/investments", async ({ request }) => {
        seen.form = await request.formData();
        return HttpResponse.json({
          batch_id: 1,
          instruments_new: 0,
          txns_imported: 0,
          txns_skipped_dupe: 0,
          rows_rejected: 0,
          already_imported: false,
          warnings: [],
        });
      }),
    );
    return seen;
  }

  async function upload(
    user: ReturnType<typeof renderWithProviders>["user"],
    container: HTMLElement,
  ) {
    const input = container.querySelector<HTMLInputElement>('input[type="file"]');
    await user.upload(input!, csv);
    await user.click(screen.getByRole("button", { name: "Import transactions" }));
  }

  it("preselects the oldest account, where earlier imports landed", async () => {
    // Listed by name, so the oldest (lowest id) is not first in the list.
    server.use(
      http.get("*/api/v1/investment-accounts", () =>
        HttpResponse.json([mockInvestmentAccounts[1], mockInvestmentAccounts[0]]),
      ),
    );
    const seen = captureImport();
    const { user, container } = renderWithProviders(<CsvUploadForm />);
    await screen.findByRole("option", { name: "Zerodha Demat" });

    expect(screen.getByLabelText("Import into account")).toHaveDisplayValue(
      "Zerodha Demat",
    );
    await upload(user, container);

    await expect.poll(() => seen.form?.get("account_id")).toBe("1");
  });

  it("sends the account the user picks", async () => {
    const seen = captureImport();
    const { user, container } = renderWithProviders(<CsvUploadForm />);
    await screen.findByRole("option", { name: "INDmoney US" });

    await user.selectOptions(screen.getByLabelText("Import into account"), "INDmoney US");
    await upload(user, container);

    await expect.poll(() => seen.form?.get("account_id")).toBe("2");
  });

  it("names the account the first import creates when there is none yet", async () => {
    server.use(http.get("*/api/v1/investment-accounts", () => HttpResponse.json([])));
    const seen = captureImport();
    const { user, container } = renderWithProviders(<CsvUploadForm />);

    expect(
      await screen.findByRole("option", { name: "Default Portfolio (created on import)" }),
    ).toBeInTheDocument();
    await upload(user, container);

    await expect.poll(() => seen.form).not.toBeNull();
    expect(seen.form?.has("account_id")).toBe(false);
  });

  it.each([
    ["a new import", false, true],
    ["a duplicate file", true, false],
  ])("re-reads the price status after %s only when rows landed", async (_label, dupe, expected) => {
    server.use(
      http.post("*/api/v1/imports/investments", () =>
        HttpResponse.json({
          batch_id: 1,
          instruments_new: 0,
          txns_imported: 1,
          txns_skipped_dupe: 0,
          rows_rejected: 0,
          already_imported: dupe,
          warnings: [],
        }),
      ),
    );
    const { user, container, queryClient } = renderWithProviders(<CsvUploadForm />);
    await screen.findByRole("option", { name: "Zerodha Demat" });
    const spy = vi.spyOn(queryClient, "invalidateQueries");

    await upload(user, container);

    await screen.findByText(/^Imported|already imported/);
    const hits = spy.mock.calls.filter(
      ([f]) =>
        JSON.stringify((f as { queryKey?: unknown })?.queryKey) ===
        JSON.stringify(PRICE_STATUS_KEY),
    ).length;
    expect(hits > 0).toBe(expected);
  });
});
