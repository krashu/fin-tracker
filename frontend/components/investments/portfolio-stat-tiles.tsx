"use client";

/**
 * Hero KPI Stat Tiles & Disclosures (Milestone 2 Phase 5).
 *
 * Indian retail investor KPI strip:
 * 1. Current Value & Net Invested Capital side-by-side + Net Gain (INR & %)
 * 2. Today's P&L (1D Change) with strict cashflow-stripping math
 * 3. Hero Return: Money-weighted XIRR vs. Benchmark TRI & Alpha (with TWR secondary)
 * 4. Risk Metrics: Max Drawdown (%) and Annualized Volatility (%)
 * + Scope & calculation honesty disclosures (gain basis, TRI benchmark, multi-asset scope)
 */

import type { CSSProperties, ReactNode } from "react";

import { Sensitive } from "@/components/balance-visibility";
import { Eyebrow } from "@/components/ui/eyebrow";
import { InfoTooltip } from "@/components/ui/info-tooltip";
import { formatINR, formatPercent } from "@/lib/format";
import type {
  PeriodPerformance,
  PortfolioTimeseriesPoint,
} from "@/lib/api/portfolio-timeseries";
import {
  computeOneDayChange,
  formatBenchmarkLabel,
  getScopeAssetNotes,
  ROLLING_PERIOD_LABELS,
  STALENESS_WARN_DAYS,
  type RollingPeriod,
} from "@/lib/investments";
import { cn } from "@/lib/utils";

const FIGURE = "text-[20px] font-semibold leading-none tracking-[-0.02em]";
const TABULAR: CSSProperties = {
  fontVariantNumeric: "tabular-nums lining-nums",
};
const DASH = <span className="text-muted-foreground">—</span>;

function signedRatio(value: number | null): { sign: string; color: string } {
  if (value == null) return { sign: "", color: "text-muted-foreground" };
  if (value > 0) return { sign: "+", color: "text-pos" };
  if (value < 0) return { sign: "−", color: "text-neg" };
  return { sign: "", color: "text-foreground" };
}

export type PortfolioStatTilesProps = {
  points: PortfolioTimeseriesPoint[];
  periods?: PeriodPerformance[];
  selectedPeriod: RollingPeriod;
  benchmarkName?: string | null;
  assetClasses?: string[];
  navStalenessDays?: number | null;
  isLoading?: boolean;
  className?: string;
};

export function PortfolioStatTiles({
  points,
  periods,
  selectedPeriod,
  benchmarkName = "Benchmark",
  assetClasses = [],
  navStalenessDays = null,
  isLoading = false,
  className,
}: PortfolioStatTilesProps) {
  if (isLoading || points.length === 0) {
    return (
      <div
        className={cn(
          "grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-12",
          className,
        )}
      >
        <Tile className="lg:col-span-4" label="Current Value · Invested">
          <span className={cn(FIGURE, "tabular-nums text-foreground")} style={TABULAR}>
            {DASH}
          </span>
        </Tile>
        <Tile className="lg:col-span-3" label="Today's P&L (1D)">
          <span className={cn(FIGURE, "tabular-nums text-foreground")} style={TABULAR}>
            {DASH}
          </span>
        </Tile>
        <Tile className="lg:col-span-3" label="XIRR (Annualized)">
          <span className={cn(FIGURE, "tabular-nums text-foreground")} style={TABULAR}>
            {DASH}
          </span>
        </Tile>
        <Tile className="lg:col-span-2" label="Max Drawdown">
          <span className={cn(FIGURE, "tabular-nums text-foreground")} style={TABULAR}>
            {DASH}
          </span>
        </Tile>
      </div>
    );
  }

  const benchmarkLabel = formatBenchmarkLabel(benchmarkName);
  const latestPoint = points[points.length - 1];
  const currentValue = latestPoint.portfolio_value_paise;
  const investedCapital = latestPoint.invested_capital_paise;
  const totalGain = currentValue - investedCapital;
  const totalGainPct =
    investedCapital > 0 ? totalGain / investedCapital : null;

  const gainSign = totalGain > 0 ? "+" : totalGain < 0 ? "−" : "";
  const gainColor =
    totalGain > 0 ? "text-pos" : totalGain < 0 ? "text-neg" : "text-foreground";

  // Cashflow-stripped Today's P&L (1D Change)
  const oneDay = computeOneDayChange(points);
  const oneDayParts = oneDay ? signedRatio(oneDay.changePaise) : null;
  const oneDaySign = oneDayParts?.sign ?? "";
  const oneDayColor = oneDayParts?.color ?? "text-muted-foreground";

  // Period metrics
  const periodMeta = periods?.find((p) => p.period === selectedPeriod);
  const allPeriodMeta = periods?.find((p) => p.period === "all");
  const periodDisplayLabel = ROLLING_PERIOD_LABELS[selectedPeriod];

  const twrPct = periodMeta?.twr_pct ?? null;
  const twrAnnualized = periodMeta?.twr_annualized ?? null;
  const activeDays = periodMeta?.active_days ?? 0;
  const twrParts = signedRatio(twrPct);

  // Promote XIRR as hero return for >= 1Y horizons (per GIPS & ADR-0018);
  // for sub-1Y windows, show overall XIRR (if >= 1Y) or period TWR so annualized
  // short-window extrapolations don't mislead.
  const canShowPeriodXirr = activeDays >= 365 && periodMeta?.xirr != null;
  const fallbackAllXirr =
    !canShowPeriodXirr &&
    (allPeriodMeta?.active_days ?? 0) >= 365 &&
    allPeriodMeta?.xirr != null;
  const heroXirrMeta = canShowPeriodXirr
    ? periodMeta
    : fallbackAllXirr
      ? allPeriodMeta
      : null;

  const heroXirrValue = heroXirrMeta?.xirr ?? null;
  const heroBenchmarkXirr = heroXirrMeta?.benchmark_xirr ?? null;
  const heroAlpha = heroXirrMeta?.alpha ?? null;

  const pXirrParts = signedRatio(heroXirrValue);
  const bXirrParts = signedRatio(heroBenchmarkXirr);
  const alphaParts = signedRatio(heroAlpha);

  const maxDrawdown = periodMeta?.max_drawdown ?? 0;
  const volatility = periodMeta?.volatility_annualized ?? null;

  const scopeNotes = getScopeAssetNotes(assetClasses, benchmarkLabel);
  const isNavStale =
    navStalenessDays != null && navStalenessDays >= STALENESS_WARN_DAYS;

  const twrTooltipText = (
    <div className="space-y-1">
      <p className="font-medium">
        Return independent of cashflow timing ({periodDisplayLabel})
      </p>
      <p className="text-[11px] opacity-90">
        Time-Weighted Return (TWR) measures underlying asset performance
        excluding the impact of when you deposited or withdrew money.
      </p>
      {twrAnnualized != null ? (
        <p className="text-[11px] opacity-90">
          Annualized CAGR: {twrAnnualized >= 0 ? "+" : "−"}
          {formatPercent(Math.abs(twrAnnualized), 2)} p.a.
        </p>
      ) : null}
    </div>
  );

  return (
    <div className={cn("flex flex-col gap-2.5", className)}>
      <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-12">
        {/* 1. Current Value & Invested Amount Side-by-Side + Net Gain */}
        <div className="rounded-lg border border-border bg-card p-4 lg:col-span-4">
          <div className="grid grid-cols-2 gap-3">
            <div>
              <Eyebrow>Current Value</Eyebrow>
              <div className="mt-2">
                <span
                  className={cn(FIGURE, "tabular-nums text-foreground")}
                  style={TABULAR}
                >
                  <Sensitive>{formatINR(currentValue)}</Sensitive>
                </span>
              </div>
            </div>

            <div className="border-l border-border/50 pl-3">
              <div className="flex items-center gap-1">
                <Eyebrow>Invested</Eyebrow>
                <InfoTooltip
                  label="About Net Invested Capital"
                  content="Net Invested Capital: cumulative buys, SIPs, and fees minus sale proceeds."
                />
              </div>
              <div className="mt-2">
                <span
                  className={cn(FIGURE, "tabular-nums text-foreground/90")}
                  style={TABULAR}
                >
                  <Sensitive>{formatINR(investedCapital)}</Sensitive>
                </span>
              </div>
            </div>
          </div>

          <div
            className="mt-2 flex flex-wrap items-center gap-1.5 text-[11.5px] leading-tight tabular-nums"
            style={TABULAR}
          >
            <span className="text-muted-foreground">Net Gain:</span>
            <span className={cn("font-medium", gainColor)}>
              <Sensitive>
                {gainSign}
                {formatINR(Math.abs(totalGain))}
              </Sensitive>
            </span>
            {totalGainPct != null ? (
              <span className={cn("font-medium", gainColor)}>
                ({gainSign}
                {formatPercent(Math.abs(totalGainPct), 2)})
              </span>
            ) : null}
            <InfoTooltip
              label="About Net Gain"
              content="Current Value minus Net Invested Capital. Includes unrealized gains on open holdings and booked profits from sales; excludes cash dividends (which are counted in XIRR & TWR)."
            />
          </div>
        </div>

        {/* 2. Today's P&L (1D Change, cashflow-stripped) */}
        <Tile
          className="lg:col-span-3"
          label={
            <span className="inline-flex items-center gap-1">
              <span>Today&apos;s P&amp;L (1D)</span>
              <InfoTooltip
                label="About Today's P&L"
                content="1-day market change stripped of today's SIPs, deposits, and redemptions: (V_t − V_{t−1}) − (NetInvested_t − NetInvested_{t−1})."
              />
            </span>
          }
          sub={
            oneDay ? (
              <div
                className="flex flex-wrap items-center gap-1.5 text-[11.5px] leading-tight tabular-nums"
                style={TABULAR}
              >
                {oneDay.changePct != null ? (
                  <span className={cn("font-medium", oneDayColor)}>
                    ({oneDaySign}
                    {formatPercent(Math.abs(oneDay.changePct), 2)})
                  </span>
                ) : null}
                <span className="text-muted-foreground">
                  vs {oneDay.prevDate}
                </span>
              </div>
            ) : (
              <span className="text-[11.5px] text-muted-foreground">
                Needs 2+ days of history
              </span>
            )
          }
        >
          <span
            className={cn(FIGURE, "tabular-nums", oneDayColor)}
            style={TABULAR}
          >
            {oneDay ? (
              <Sensitive>
                {oneDaySign}
                {formatINR(Math.abs(oneDay.changePaise))}
              </Sensitive>
            ) : (
              DASH
            )}
          </span>
        </Tile>

        {/* 3. Hero Return: XIRR vs. Benchmark TRI & Alpha (with TWR secondary) */}
        <Tile
          className="lg:col-span-3"
          label={
            <div className="flex items-center justify-between gap-2">
              <span>
                {canShowPeriodXirr
                  ? `XIRR (${periodDisplayLabel})`
                  : fallbackAllXirr
                    ? "XIRR (All-Time)"
                    : `Return (${periodDisplayLabel})`}
              </span>
              {twrPct != null ? (
                <span
                  className="inline-flex items-center gap-1 rounded bg-muted/70 px-1.5 py-0.5 text-[10px] font-medium normal-case tracking-normal text-muted-foreground tabular-nums"
                  style={TABULAR}
                >
                  <span>TWR:</span>
                  <span className={cn("font-semibold", twrParts.color)}>
                    {twrParts.sign}
                    {formatPercent(Math.abs(twrPct), 2)}
                  </span>
                  <InfoTooltip
                    label="About TWR"
                    content={twrTooltipText}
                  />
                </span>
              ) : null}
            </div>
          }
          sub={
            heroXirrMeta && heroBenchmarkXirr != null ? (
              <div
                className="flex flex-wrap items-center gap-x-1.5 gap-y-0.5 text-[11.5px] leading-tight tabular-nums"
                style={TABULAR}
              >
                <span className="text-muted-foreground">{benchmarkLabel}:</span>
                <span className={cn("font-medium", bXirrParts.color)}>
                  {bXirrParts.sign}
                  {formatPercent(Math.abs(heroBenchmarkXirr), 2)}
                </span>
                <span className="text-muted-foreground">·</span>
                <span className="text-muted-foreground">Alpha:</span>
                <span className={cn("font-semibold", alphaParts.color)}>
                  {heroAlpha != null
                    ? `${alphaParts.sign}${formatPercent(Math.abs(heroAlpha), 2)}`
                    : "—"}
                </span>
              </div>
            ) : (
              <span className="text-[11.5px] text-muted-foreground">
                {activeDays < 365
                  ? `XIRR shown for ≥ 1Y horizons (${activeDays}d active)`
                  : "Money-weighted annualized return"}
              </span>
            )
          }
        >
          <span
            className={cn(
              FIGURE,
              "tabular-nums",
              heroXirrValue != null ? pXirrParts.color : twrParts.color,
            )}
            style={TABULAR}
          >
            {heroXirrValue != null ? (
              <>
                {pXirrParts.sign}
                {formatPercent(Math.abs(heroXirrValue), 2)}
              </>
            ) : twrPct != null ? (
              <>
                {twrParts.sign}
                {formatPercent(Math.abs(twrPct), 2)}
              </>
            ) : (
              DASH
            )}
          </span>
        </Tile>

        {/* 4. Risk Metrics: Max Drawdown & Annualized Volatility */}
        <Tile
          className="lg:col-span-2"
          label={
            <span className="inline-flex items-center gap-1">
              <span>Max Drawdown</span>
              <InfoTooltip
                label="About Max Drawdown"
                content="Peak-to-trough decline on unitized TWR index, unaffected by cash deposits or withdrawals."
              />
            </span>
          }
          sub={
            volatility != null ? (
              <span
                className="text-muted-foreground text-[11.5px] tabular-nums"
                style={TABULAR}
              >
                Ann. Volatility: {formatPercent(volatility, 2)}
              </span>
            ) : (
              <span className="text-muted-foreground text-[11.5px]">
                Annualized std. dev.
              </span>
            )
          }
        >
          <span
            className={cn(
              FIGURE,
              "tabular-nums",
              maxDrawdown < 0 ? "text-neg" : "text-foreground",
            )}
            style={TABULAR}
          >
            {maxDrawdown !== 0
              ? `${(maxDrawdown * 100).toFixed(2)}%`
              : "0.00%"}
          </span>
        </Tile>
      </div>

      {/* Honesty & Methodology Disclosures */}
      <div className="flex flex-wrap items-center gap-x-4 gap-y-1 rounded-lg border border-border/50 bg-muted/25 px-3.5 py-2 text-[11px] text-muted-foreground">
        <span>
          <strong className="font-medium text-foreground/80">Net Gain:</strong>{" "}
          Includes unrealized P&amp;L + booked profits (excludes cash dividends,
          which are included in XIRR &amp; TWR).
        </span>
        <span>
          <strong className="font-medium text-foreground/80">Benchmark:</strong>{" "}
          {benchmarkLabel} (post-expense Direct Growth fund NAV, total return).
        </span>
        {scopeNotes.map((note) => (
          <span
            key={note}
            className="text-amber-700 dark:text-amber-400 font-medium"
          >
            {note}
          </span>
        ))}
        {isNavStale ? (
          <span className="text-amber-700 dark:text-amber-400 font-medium">
            ⚠ Oldest holding NAV is {navStalenessDays}d old — refresh prices for
            latest valuation.
          </span>
        ) : null}
      </div>
    </div>
  );
}

function Tile({
  label,
  children,
  sub,
  className,
}: {
  label: ReactNode;
  children: ReactNode;
  sub?: ReactNode;
  className?: string;
}) {
  return (
    <div className={cn("rounded-lg border border-border bg-card p-4", className)}>
      <Eyebrow>{label}</Eyebrow>
      <div className="mt-2">{children}</div>
      {sub != null ? (
        <div className="mt-2 text-[11.5px] leading-none">{sub}</div>
      ) : null}
    </div>
  );
}
