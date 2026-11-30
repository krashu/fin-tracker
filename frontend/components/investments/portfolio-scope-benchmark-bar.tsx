"use client";

/**
 * Scope, Period & Benchmark Switcher Bar (Milestone 2 Phase 5).
 *
 * Controls:
 * - Row 1: Account scope pills (All Holdings, individual Demat / MF / US / FD accounts)
 *          cleanly separated from Holder/Entity filter (Family (Self))
 * - Row 2: Synchronized timeframe selector (FYTD, 1M, 3M, 6M, 1Y, 3Y, 5Y, All)
 *          + Benchmark dropdown (Nifty 50 TRI, Nifty Next 50 TRI, S&P 500 TRI, etc.)
 */

import { PickerButton } from "@/components/form/fields";
import { Badge } from "@/components/ui/badge";
import { DropdownMenuItem } from "@/components/ui/dropdown-menu";
import { Pill } from "@/components/ui/pill";
import type { Benchmark } from "@/lib/api/client";
import type { ScopeType } from "@/lib/api/portfolio-timeseries";
import {
  ACCOUNT_TYPE_BADGE_LABELS,
  formatBenchmarkLabel,
  ROLLING_PERIOD_LABELS,
  ROLLING_PERIODS,
  type RollingPeriod,
} from "@/lib/investments";
import type { InvestmentAccountRead } from "@/lib/types/investment-accounts";
import { cn } from "@/lib/utils";

export type PortfolioScopeBenchmarkBarProps = {
  scope: ScopeType;
  selectedAccountId: number | null;
  accounts: InvestmentAccountRead[];
  benchmarks: Benchmark[];
  selectedBenchmarkId: number | null;
  selectedPeriod?: RollingPeriod;
  onScopeChange: (scope: ScopeType, accountId?: number | null) => void;
  onBenchmarkChange: (benchmarkId: number) => void;
  onSelectPeriod?: (period: RollingPeriod) => void;
  isLoading?: boolean;
  className?: string;
};

export function PortfolioScopeBenchmarkBar({
  scope,
  selectedAccountId,
  accounts,
  benchmarks,
  selectedBenchmarkId,
  selectedPeriod = "all",
  onScopeChange,
  onBenchmarkChange,
  onSelectPeriod,
  isLoading = false,
  className,
}: PortfolioScopeBenchmarkBarProps) {
  const isAll =
    scope === "all" || (scope === "account" && selectedAccountId === null);
  const selectedBenchmark =
    benchmarks.find((b) => b.id === selectedBenchmarkId) ??
    benchmarks[0] ??
    null;

  return (
    <div
      className={cn(
        "flex flex-col gap-2.5 border-b border-border/40 pb-3 pt-1",
        className,
      )}
    >
      {/* Row 1: Account Scope Pills (left) + Separated Holder Filter (right) */}
      <div className="flex flex-col gap-2 sm:flex-row sm:items-center sm:justify-between">
        <div className="flex flex-wrap items-center gap-1.5 min-w-0">
          <span className="text-[11.5px] font-medium text-muted-foreground mr-1">
            Scope:
          </span>

          {/* All Holdings */}
          <Pill
            active={isAll}
            onClick={() => onScopeChange("all", null)}
            className="cursor-pointer gap-1.5"
            aria-pressed={isAll}
          >
            <span>All Holdings</span>
            {accounts.length > 0 ? (
              <Badge
                variant={isAll ? "secondary" : "default"}
                size="sm"
                className="text-[10px] px-1"
              >
                {accounts.length}
              </Badge>
            ) : null}
          </Pill>

          {/* Individual Accounts */}
          {accounts.map((acc) => {
            const isSelected =
              scope === "account" && selectedAccountId === acc.id;
            const typeBadge =
              ACCOUNT_TYPE_BADGE_LABELS[acc.account_type] ?? acc.account_type;
            return (
              <Pill
                key={acc.id}
                active={isSelected}
                onClick={() => onScopeChange("account", acc.id)}
                className="cursor-pointer gap-1.5"
                aria-pressed={isSelected}
              >
                <span>{acc.name}</span>
                <Badge
                  variant="outline"
                  size="sm"
                  className={cn(
                    "text-[9.5px] px-1",
                    isSelected
                      ? "border-accent-foreground/30 text-accent-foreground"
                      : "border-border text-muted-foreground",
                  )}
                >
                  {typeBadge}
                </Badge>
              </Pill>
            );
          })}
        </div>

        {/* Separated Holder / Entity Filter */}
        <div className="flex items-center gap-1.5 shrink-0 sm:border-l sm:border-border/60 sm:pl-3">
          <span className="text-[11.5px] font-medium text-muted-foreground">
            Holder:
          </span>
          <Pill
            active={scope === "member"}
            onClick={() => onScopeChange("member", null)}
            className="cursor-pointer"
            aria-pressed={scope === "member"}
          >
            <span>Family (Self)</span>
          </Pill>
        </div>
      </div>

      {/* Row 2: Synchronized Timeframe Selector (left) + Benchmark Picker (right) */}
      <div className="flex flex-col gap-2 border-t border-border/30 pt-2.5 sm:flex-row sm:items-center sm:justify-between">
        {onSelectPeriod ? (
          <div className="flex flex-wrap items-center gap-1">
            <span className="text-[11.5px] font-medium text-muted-foreground mr-1">
              Period:
            </span>
            {ROLLING_PERIODS.map((p) => (
              <Pill
                key={p}
                size="sm"
                active={selectedPeriod === p}
                onClick={() => onSelectPeriod(p)}
                className="cursor-pointer text-[11px] px-2"
                aria-pressed={selectedPeriod === p}
                title={
                  p === "FYTD"
                    ? "Indian Financial Year to Date (1 Apr – today)"
                    : undefined
                }
              >
                {ROLLING_PERIOD_LABELS[p]}
              </Pill>
            ))}
          </div>
        ) : (
          <div />
        )}

        {/* Benchmark Dropdown */}
        <div className="flex items-center gap-2 shrink-0">
          <span className="text-[11.5px] font-medium text-muted-foreground whitespace-nowrap">
            Benchmark:
          </span>
          <div className="w-52">
            <PickerButton
              label={formatBenchmarkLabel(selectedBenchmark?.name ?? "Nifty 50")}
              muted={isLoading}
            >
              {benchmarks.map((b) => (
                <DropdownMenuItem
                  key={b.id}
                  onSelect={() => onBenchmarkChange(b.id)}
                  className="cursor-pointer"
                >
                  <div className="flex items-center justify-between w-full gap-2">
                    <span className="flex items-center gap-1.5">
                      <span>{b.name}</span>
                      <Badge
                        variant="outline"
                        size="sm"
                        className="text-[9px] px-1 text-muted-foreground"
                      >
                        TRI
                      </Badge>
                    </span>
                    {b.id === selectedBenchmark?.id ? (
                      <span className="text-primary text-xs">✓</span>
                    ) : null}
                  </div>
                </DropdownMenuItem>
              ))}
            </PickerButton>
          </div>
        </div>
      </div>
    </div>
  );
}
