import type { QueryClient } from "@tanstack/react-query";

/**
 * Invalidate every cache that a merchant→category/label *learning* event can
 * change: the rules list (`/settings/rules`), the tagging-health tiles
 * (`/dashboard`), and any open import review queue's per-row confidence.
 *
 * Call this from every mutation that learns or mutates a rule — the import
 * commit (the primary learning event), board txn create/edit and the board's bulk
 * categorise (which run `learn_merchant_memory` server-side), applying a correction to
 * past rows, archiving a category with "move its transactions" (it teaches once per
 * merchant), the category/label managers (a
 * delete/rename changes which rules are live / their joined names), and the
 * ALIAS manager's create / rename-canonical / delete (ADR-0011: an alias decides
 * which raw descriptors fold into one canonical, so every one of the three
 * re-shapes the grouped rules list and the review queue's per-row confidence).
 * Without it, with `staleTime: 30_000` + `refetchOnWindowFocus: false`, those
 * surfaces serve a stale list and rule actions can 404 on a now-deleted id.
 *
 * `["candidates"]` is intentionally the bare prefix so it matches every
 * `["candidates", batchId]`.
 */
/**
 * Invalidate `/settings/categories` stats query (`txn_count`, averages, `rule_count`) without
 * evicting the plain `["categories"]` picker cache.
 */
export function invalidateCategoryStats(qc: QueryClient): void {
  qc.invalidateQueries({
    queryKey: ["categories", { includeStats: true }],
    exact: true,
  });
}

export function invalidateRules(qc: QueryClient): void {
  qc.invalidateQueries({ queryKey: ["rules"] });
  qc.invalidateQueries({ queryKey: ["dashboards", "tagging-stats"] });
  qc.invalidateQueries({ queryKey: ["candidates"] });
  invalidateCategoryStats(qc);
}

/**
 * Invalidate every cache that a peer contact or peer entry mutation can change:
 * the friends contacts list, contact ledger entries, friends summary
 * (`/friends`), and any dashboard metrics that reflect fronted card usage or
 * net personal spend (`["dashboards"]`).
 *
 * Call this from every mutation that creates, edits, archives, settles, or deletes
 * peer contacts or peer entries, or deletes transactions that may have had linked peer entries.
 */
export function invalidateFriends(qc: QueryClient): void {
  qc.invalidateQueries({ queryKey: ["friends"] });
  qc.invalidateQueries({ queryKey: ["dashboards"] });
  qc.invalidateQueries({ queryKey: ["net-worth"] });
}

/**
 * Invalidate net worth and cashflow waterfall caches on transaction / investment / peer mutations.
 */
export function invalidateNetWorth(qc: QueryClient): void {
  qc.invalidateQueries({ queryKey: ["net-worth"] });
  qc.invalidateQueries({ queryKey: ["dashboards", "cashflow-waterfall"] });
}

/**
 * Invalidate every cache that an investment account mutation can change:
 * the investment accounts list (`/investment-accounts`) and computed holdings (`["holdings"]`).
 *
 * Call this from every mutation that creates, updates, or deletes investment accounts.
 */
export function invalidateInvestmentAccounts(qc: QueryClient): void {
  qc.invalidateQueries({ queryKey: ["investment-accounts"] });
  qc.invalidateQueries({ queryKey: ["holdings"] });
}

/**
 * Invalidate everything valued from prices, after a sync run lands (or a manual refresh
 * finishes): holdings and their per-row values (`["holdings"]`), the portfolio tiles,
 * performance and timeseries (`["portfolio"]`), the dashboard cards that fold in
 * investments (`["dashboards"]`), net worth and its timeline (`["net-worth"]`), the
 * rebalancing evaluation, which weighs holdings by value (`["rebalancing"]`), and the
 * instrument list, whose rows carry `current_nav` (`["instruments"]`).
 *
 * Call this from the price-status hook and the refresh button, never per component.
 */
export function invalidatePrices(qc: QueryClient): void {
  qc.invalidateQueries({ queryKey: ["holdings"] });
  qc.invalidateQueries({ queryKey: ["portfolio"] });
  qc.invalidateQueries({ queryKey: ["dashboards"] });
  qc.invalidateQueries({ queryKey: ["net-worth"] });
  qc.invalidateQueries({ queryKey: ["rebalancing"] });
  qc.invalidateQueries({ queryKey: ["instruments"] });
}
