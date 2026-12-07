"use client";

/**
 * Investment CSV upload (PRD §F7). Choose a broker transaction export (e.g. a Zerodha
 * Console tradebook), pick the asset class and the investment account for the file →
 * POST /imports/investments. No review queue, so on success we stay and render a summary inline:
 * counts plus any PII-safe per-row warnings (line number + reason). A repo-tracked
 * header-alias map means the raw export usually needs no column renaming.
 */
import { useState } from "react";
import Link from "next/link";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { Button } from "@/components/ui/button";
import { IconDoc, IconUpload } from "@/components/icons";
import { Field } from "@/components/form/fields";
import {
  ApiError,
  createInvestmentCsvImport,
  listAssetClassCurrencies,
  type AssetClassCurrencies,
  type AssetClass,
  type InvestmentCsvImportSummary,
} from "@/lib/api/client";
import { getInvestmentAccounts } from "@/lib/api/investment-accounts";
import { ASSET_CLASS_LABELS } from "@/lib/investments";
import { PRICE_STATUS_KEY } from "@/lib/queries/prices";
import { cn } from "@/lib/utils";

// Derived from the one label map (as add-instrument.tsx already does) rather than a
// second hand-written list. The old array had drifted on five of nine labels — the same
// class read "Indian stocks" here and "Indian equity" on /holdings — and its
// `{value,label}[]` type is satisfied by any subset, so a 10th asset class would have
// silently had no option here while tsc caught it in the Record.
const ASSET_CLASSES = Object.keys(ASSET_CLASS_LABELS) as AssetClass[];

/** "Some classes must be priced in one currency: Indian equity, Indian MF and NPS rows in INR;
 * US equity and US ETF rows in USD." Built from the server's rule: the classes with one currency, grouped by currency
 * in server order. Empty until the rule loads (or if it fails). */
function fixedCurrencyNote(rules: AssetClassCurrencies[] | undefined): string {
  const byCurrency = new Map<string, string[]>();
  for (const r of rules ?? []) {
    if (r.currencies.length !== 1) continue;
    const labels = byCurrency.get(r.currencies[0]) ?? [];
    labels.push(ASSET_CLASS_LABELS[r.asset_class]);
    byCurrency.set(r.currencies[0], labels);
  }
  const clauses = [...byCurrency].map(([currency, labels]) => {
    const list =
      labels.length > 1
        ? `${labels.slice(0, -1).join(", ")} and ${labels[labels.length - 1]}`
        : labels[0];
    return `${list} rows in ${currency}`;
  });
  if (clauses.length === 0) return "";
  return `Some classes must be priced in one currency: ${clauses.join("; ")}.`;
}

export function CsvUploadForm() {
  const queryClient = useQueryClient();
  const rules = useQuery({
    queryKey: ["asset-class-currencies"],
    queryFn: listAssetClassCurrencies,
    staleTime: Infinity,
  });
  const accounts = useQuery({
    queryKey: ["investment-accounts", { is_active: true }],
    queryFn: () => getInvestmentAccounts({ is_active: true }),
  });
  const [file, setFile] = useState<File | null>(null);
  const [xlsNotice, setXlsNotice] = useState(false);
  const [assetClass, setAssetClass] = useState<AssetClass>("indian_equity");
  // The user's pick; until then (or if it leaves the list) the oldest account, which is
  // where the server's default put every earlier import. null only with no accounts yet:
  // the server then creates "Default Portfolio".
  const [accountId, setAccountId] = useState<number | null>(null);
  const accountList = accounts.data ?? [];
  const selectedAccountId = accountList.some((a) => a.id === accountId)
    ? accountId
    : accountList.reduce<number | null>(
        (oldest, a) => (oldest === null || a.id < oldest ? a.id : oldest),
        null,
      );
  const [summary, setSummary] = useState<InvestmentCsvImportSummary | null>(
    null,
  );

  const mutation = useMutation({
    mutationFn: (vars: {
      file: File;
      asset_class: AssetClass;
      account_id: number | null;
    }) => createInvestmentCsvImport(vars),
    onSuccess: (s) => {
      setSummary(s);
      // A fresh import writes instruments + investment txns, so the cached
      // Transactions / Holdings / Portfolio / dashboard net-worth views are now
      // stale (PRD §F9). Mirror the manual-entry nudge; skip when the file was a
      // duplicate (nothing changed). Prefix keys fan out to all descendants.
      if (!s.already_imported) {
        queryClient.invalidateQueries({
          queryKey: ["investment-transactions"],
        });
        queryClient.invalidateQueries({ queryKey: ["instruments"] });
        // The first import can create the default account the picker lists.
        queryClient.invalidateQueries({ queryKey: ["investment-accounts"] });
        queryClient.invalidateQueries({ queryKey: ["holdings"] });
        queryClient.invalidateQueries({ queryKey: ["portfolio"] });
        queryClient.invalidateQueries({ queryKey: ["dashboards"] });
        // A sell or same-day buy can change the F11 statement.
        queryClient.invalidateQueries({ queryKey: ["tax"] });
        // The backend nudges a price run after an import; re-read the status so it is seen.
        queryClient.invalidateQueries({ queryKey: PRICE_STATUS_KEY });
      }
    },
  });

  function handleUpload() {
    if (file == null || xlsNotice) return;
    setSummary(null);
    mutation.mutate({
      file,
      asset_class: assetClass,
      account_id: selectedAccountId,
    });
  }

  // Wait for the account list, or the upload would go to an account the user never saw.
  const canSubmit =
    file != null && !xlsNotice && !mutation.isPending && !accounts.isPending;

  return (
    <div className="flex max-w-xl flex-col gap-4">
      <Field label="Transaction file (CSV or Excel)">
        {/* sr-only (not hidden) keeps the file input in the tab order + a11y tree;
            the visible label is the button and shows the focus ring via has-[]. */}
        <label className="flex cursor-pointer items-center gap-2 rounded-md border border-border bg-background px-2.5 py-2 text-[12.5px] transition-colors hover:bg-muted/50 has-[:focus-visible]:ring-2 has-[:focus-visible]:ring-ring">
          <input
            type="file"
            accept=".csv,.xlsx,.xls,text/csv,application/vnd.openxmlformats-officedocument.spreadsheetml.sheet,application/vnd.ms-excel"
            className="sr-only"
            onChange={(e) => {
              const selected = e.target.files?.[0] ?? null;
              setFile(selected);
              setXlsNotice(Boolean(selected?.name.toLowerCase().endsWith(".xls")));
            }}
          />
          <IconDoc className="size-3.5 shrink-0 text-muted-foreground" />
          <span
            className={cn(
              "truncate",
              file ? "text-foreground" : "text-muted-foreground",
            )}
          >
            {file ? file.name : "Choose a CSV or Excel file…"}
          </span>
        </label>
      </Field>

      {xlsNotice ? (
        <p className="-mt-2 text-[12px] text-neg">
          Legacy .xls format is not supported. Please save or export as .xlsx or .csv.
        </p>
      ) : null}

      <Field label="Import into account">
        <select
          value={selectedAccountId ?? ""}
          onChange={(e) =>
            setAccountId(e.target.value === "" ? null : Number(e.target.value))
          }
          className="w-full rounded-md border border-border bg-background px-2.5 py-2 text-[12.5px] text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
        >
          {accountList.length === 0 ? (
            <option value="">Default Portfolio (created on import)</option>
          ) : null}
          {accountList.map((a) => (
            <option key={a.id} value={a.id}>
              {a.name}
            </option>
          ))}
        </select>
      </Field>
      <p className="-mt-2 text-[11.5px] text-muted-foreground">
        Rows already held in any account are skipped as duplicates, so
        re-importing a file into a different account will not move them.
      </p>

      <Field label="Asset class for this file">
        <select
          value={assetClass}
          onChange={(e) => setAssetClass(e.target.value as AssetClass)}
          className="w-full rounded-md border border-border bg-background px-2.5 py-2 text-[12.5px] text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
        >
          {ASSET_CLASSES.map((c) => (
            <option key={c} value={c}>
              {ASSET_CLASS_LABELS[c]}
            </option>
          ))}
        </select>
      </Field>
      <p className="-mt-2 text-[11.5px] text-muted-foreground">
        Applied to rows without an asset-class column. Prices in INR or USD
        import; a row in any other currency is skipped with a warning (the rest
        of the file still imports). {fixedCurrencyNote(rules.data)}
      </p>

      {mutation.isError ? (
        <p className="text-[12px] text-neg">
          {mutation.error instanceof ApiError
            ? mutation.error.detail
            : "Couldn’t import — try again."}
        </p>
      ) : null}

      {summary ? <CsvSummary summary={summary} /> : null}

      <div>
        <Button
          type="button"
          onClick={handleUpload}
          disabled={!canSubmit}
          className="h-9 gap-1.5 px-3.5 text-[12.5px] font-medium"
        >
          <IconUpload className="size-3.5" />
          {mutation.isPending ? "Importing…" : "Import transactions"}
        </Button>
      </div>
    </div>
  );
}

export function CsvSummary({ summary }: { summary: InvestmentCsvImportSummary }) {
  return (
    <div className="flex flex-col gap-3 rounded-md border border-border bg-muted/40 px-3 py-2.5 text-[12.5px]">
      {summary.already_imported ? (
        <p className="text-foreground">
          This file was already imported — nothing new to add.
        </p>
      ) : (
        <p className="text-foreground">
          Imported <span className="font-medium">{summary.txns_imported}</span>{" "}
          transaction{summary.txns_imported === 1 ? "" : "s"} (
          <span className="font-medium">{summary.instruments_new}</span> new
          instrument{summary.instruments_new === 1 ? "" : "s"})
          {summary.txns_skipped_dupe > 0
            ? `, skipped ${summary.txns_skipped_dupe} duplicate${
                summary.txns_skipped_dupe === 1 ? "" : "s"
              }`
            : ""}
          {summary.rows_rejected > 0
            ? `, rejected ${summary.rows_rejected} row${
                summary.rows_rejected === 1 ? "" : "s"
              }`
            : ""}
          .
        </p>
      )}

      {summary.warnings.length > 0 ? (
        <div className="flex flex-col gap-1">
          <p className="font-medium text-foreground">
            {summary.warnings.length} warning
            {summary.warnings.length === 1 ? "" : "s"}:
          </p>
          <ul className="ml-3 list-disc text-muted-foreground">
            {summary.warnings.map((w, i) => (
              <li key={i}>{w}</li>
            ))}
          </ul>
        </div>
      ) : null}

      <p className="text-muted-foreground">
        Current value and P&amp;L stay blank until you set each instrument’s
        NAV.{" "}
        <Link
          href="/holdings"
          className="font-medium text-primary hover:underline"
        >
          View holdings
        </Link>{" "}
        ·{" "}
        <Link
          href="/portfolio"
          className="font-medium text-primary hover:underline"
        >
          View portfolio
        </Link>
      </p>
    </div>
  );
}
