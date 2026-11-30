"use client";

/**
 * Portfolio Valuation & Capital Curve Chart (Milestone 2 Phase 5).
 *
 * Dual-series Area/Line chart comparing Portfolio Value (INR) against Net Invested Capital (INR).
 * Includes an explicit toggle for the counterfactual benchmark replay ("If invested in Nifty 50 TRI").
 * Respects rupee privacy masking via `useBalanceHidden()`.
 */

import { useMemo, useState } from "react";
import {
  Area,
  CartesianGrid,
  ComposedChart,
  Line,
  XAxis,
  YAxis,
} from "recharts";

import { useBalanceHidden, Sensitive } from "@/components/balance-visibility";
import { Badge } from "@/components/ui/badge";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import {
  ChartContainer,
  ChartTooltip,
  type ChartConfig,
} from "@/components/ui/chart";
import { InfoTooltip } from "@/components/ui/info-tooltip";
import { compactINR, formatINR } from "@/lib/format";
import {
  filterPointsByPeriod,
  formatBenchmarkLabel,
  type RollingPeriod,
} from "@/lib/investments";
import type {
  PeriodPerformance,
  PortfolioTimeseriesPoint,
} from "@/lib/api/portfolio-timeseries";
import { cn } from "@/lib/utils";

const CHART_CONFIG = {
  valuePaise: {
    label: "Portfolio Value",
    color: "var(--primary)",
  },
  investedPaise: {
    label: "Net Invested Capital",
    color: "#64748b",
  },
  mpmePaise: {
    label: "If invested in Benchmark",
    color: "#d97706",
  },
} satisfies ChartConfig;

export type ValuationCapitalChartProps = {
  points: PortfolioTimeseriesPoint[];
  periods?: PeriodPerformance[];
  benchmarkName?: string | null;
  selectedPeriod: RollingPeriod;
  className?: string;
};

export function ValuationCapitalChart({
  points,
  periods,
  benchmarkName = "Benchmark",
  selectedPeriod,
  className,
}: ValuationCapitalChartProps) {
  const { hidden } = useBalanceHidden();
  const [showCounterfactual, setShowCounterfactual] = useState(true);
  const benchmarkLabel = formatBenchmarkLabel(benchmarkName);

  // Filter points for the selected period
  const scopedPoints = useMemo(
    () => filterPointsByPeriod(points, selectedPeriod, periods),
    [points, selectedPeriod, periods],
  );

  // Keep paise units consistent throughout chartData to avoid double-division bugs
  const chartData = useMemo(() => {
    return scopedPoints.map((p) => ({
      date: p.date,
      valuePaise: p.portfolio_value_paise,
      investedPaise: p.invested_capital_paise,
      mpmePaise: p.benchmark_value_paise,
      gainPaise: p.portfolio_value_paise - p.invested_capital_paise,
    }));
  }, [scopedPoints]);

  const latestPoint = chartData[chartData.length - 1];
  const hasData = chartData.length > 0;

  const counterfactualExplainer = `Counterfactual cashflow replay: shows what your portfolio would be worth if every buy, SIP, and withdrawal had been invested in ${benchmarkLabel} on the exact same dates.`;

  return (
    <Card className={cn("overflow-hidden", className)}>
      <CardHeader className="flex flex-col gap-3 pb-3 sm:flex-row sm:items-center sm:justify-between">
        <div>
          <div className="flex items-center gap-2">
            <CardTitle className="text-base font-semibold">
              Valuation &amp; Capital Curve
            </CardTitle>
            {latestPoint ? (
              <Badge
                variant="outline"
                size="sm"
                className="tabular-nums text-[11px]"
              >
                <Sensitive>{formatINR(latestPoint.valuePaise)}</Sensitive>
              </Badge>
            ) : null}
          </div>
          <p className="text-[12px] text-muted-foreground mt-0.5">
            Portfolio market value against cumulative net capital invested
          </p>
        </div>

        <div className="flex items-center gap-1.5 shrink-0">
          {/* Explicit counterfactual benchmark toggle */}
          <button
            type="button"
            onClick={() => setShowCounterfactual((prev) => !prev)}
            className={cn(
              "inline-flex items-center gap-1.5 rounded-md border px-2.5 py-1 text-[11px] font-medium transition-colors cursor-pointer",
              showCounterfactual
                ? "border-amber-500/40 bg-amber-500/10 text-amber-700 dark:text-amber-300"
                : "border-border bg-card text-muted-foreground hover:bg-muted hover:text-foreground",
            )}
            aria-pressed={showCounterfactual}
          >
            <span
              className={cn(
                "inline-block h-0 w-3 border-t-2 border-dashed",
                showCounterfactual
                  ? "border-amber-600 dark:border-amber-400"
                  : "border-muted-foreground/50",
              )}
            />
            <span>If invested in {benchmarkLabel}</span>
          </button>
          <InfoTooltip
            label={`About ${benchmarkLabel} counterfactual replay`}
            content={counterfactualExplainer}
          />
        </div>
      </CardHeader>

      <CardContent className="pt-2">
        {!hasData ? (
          <div className="flex h-[280px] w-full items-center justify-center rounded-lg border border-dashed border-border text-[13px] text-muted-foreground">
            No valuation points recorded for this period.
          </div>
        ) : (
          <div className="relative">
            <ChartContainer
              config={CHART_CONFIG}
              className={cn(
                "aspect-auto h-[290px] w-full",
                hidden && "pointer-events-none select-none blur-sm",
              )}
            >
              <ComposedChart
                syncId="portfolio-hub-timeline"
                data={chartData}
                margin={{ left: 8, right: 12, top: 12, bottom: 4 }}
              >
                <defs>
                  <linearGradient id="valGrad" x1="0" y1="0" x2="0" y2="1">
                    <stop
                      offset="5%"
                      stopColor="var(--color-valuePaise)"
                      stopOpacity={0.2}
                    />
                    <stop
                      offset="95%"
                      stopColor="var(--color-valuePaise)"
                      stopOpacity={0.0}
                    />
                  </linearGradient>
                </defs>

                <CartesianGrid vertical={false} strokeDasharray="3 3" />
                <XAxis
                  dataKey="date"
                  tickLine={false}
                  axisLine={false}
                  tickMargin={8}
                  minTickGap={28}
                  tickFormatter={(d: string) => {
                    const parts = d.split("-");
                    if (parts.length >= 3) {
                      const m = parseInt(parts[1], 10);
                      const monthNames = [
                        "",
                        "Jan",
                        "Feb",
                        "Mar",
                        "Apr",
                        "May",
                        "Jun",
                        "Jul",
                        "Aug",
                        "Sep",
                        "Oct",
                        "Nov",
                        "Dec",
                      ];
                      return `${monthNames[m]} '${parts[0].slice(2)}`;
                    }
                    return d;
                  }}
                  className="text-[10px]"
                />
                <YAxis
                  tickLine={false}
                  axisLine={false}
                  width={54}
                  tickFormatter={(paise: number) => compactINR(paise)}
                  className="text-[10px] tabular-nums"
                />

                <ChartTooltip
                  content={({ active, payload }) => {
                    if (!active || !payload?.length) return null;
                    const d = payload[0].payload;
                    const val = d.valuePaise as number;
                    const inv = d.investedPaise as number;
                    const mpmeVal = d.mpmePaise as number | null;
                    const gain = d.gainPaise as number;

                    return (
                      <div className="rounded-lg border border-border bg-card p-2.5 shadow-md text-xs min-w-[230px] space-y-1.5">
                        <div className="border-b border-border/60 pb-1 text-[11px] tabular-nums text-muted-foreground">
                          {d.date}
                        </div>

                        <div className="flex items-center justify-between gap-3">
                          <span className="flex items-center gap-1.5 text-foreground/80">
                            <span className="size-2 rounded-full bg-primary" />
                            Portfolio Value:
                          </span>
                          <span className="font-semibold tabular-nums text-foreground">
                            {formatINR(val)}
                          </span>
                        </div>

                        <div className="flex items-center justify-between gap-3">
                          <span className="flex items-center gap-1.5 text-muted-foreground">
                            <span className="size-2 rounded-full bg-slate-500" />
                            Invested Capital:
                          </span>
                          <span className="tabular-nums text-muted-foreground">
                            {formatINR(inv)}
                          </span>
                        </div>

                        <div className="flex items-center justify-between gap-3 border-t border-border/40 pt-1 text-[11px]">
                          <span className="text-muted-foreground">
                            Net Gain (excl. div):
                          </span>
                          <span
                            className={cn(
                              "font-medium tabular-nums",
                              gain > 0
                                ? "text-pos"
                                : gain < 0
                                  ? "text-neg"
                                  : "text-foreground",
                            )}
                          >
                            {gain >= 0 ? "+" : ""}
                            {formatINR(gain)}
                          </span>
                        </div>

                        {showCounterfactual && mpmeVal != null ? (
                          <div className="flex items-center justify-between gap-3 border-t border-border/40 pt-1 text-[11px]">
                            <span className="flex items-center gap-1 text-amber-600 dark:text-amber-400">
                              <span className="size-1.5 rounded-full bg-amber-500" />
                              If invested in {benchmarkLabel}:
                            </span>
                            <span className="tabular-nums text-amber-600 dark:text-amber-400">
                              {formatINR(mpmeVal)}
                            </span>
                          </div>
                        ) : null}
                      </div>
                    );
                  }}
                />

                {/* Net Invested Capital Line */}
                <Line
                  dataKey="investedPaise"
                  name="Invested"
                  type="stepAfter"
                  stroke="var(--color-investedPaise)"
                  strokeWidth={1.75}
                  strokeDasharray="3 3"
                  dot={false}
                  isAnimationActive={false}
                />

                {/* Benchmark Counterfactual Line */}
                {showCounterfactual ? (
                  <Line
                    dataKey="mpmePaise"
                    name={`If invested in ${benchmarkLabel}`}
                    type="monotone"
                    stroke="var(--color-mpmePaise)"
                    strokeWidth={1.5}
                    strokeDasharray="4 2"
                    dot={false}
                    isAnimationActive={false}
                  />
                ) : null}

                {/* Portfolio Value Area */}
                <Area
                  dataKey="valuePaise"
                  name="Value"
                  type="monotone"
                  stroke="var(--color-valuePaise)"
                  strokeWidth={2}
                  fill="url(#valGrad)"
                  dot={false}
                  isAnimationActive={false}
                />
              </ComposedChart>
            </ChartContainer>

            <div className="mt-2 flex flex-wrap items-center gap-4 text-[11px] text-muted-foreground">
              <span className="flex items-center gap-1.5">
                <span className="size-2 rounded-full bg-primary" />
                Portfolio Value
              </span>
              <span className="flex items-center gap-1.5">
                <span className="inline-block h-0 w-3.5 border-t-2 border-dashed border-slate-500" />
                Net Invested Capital (cash in/out)
              </span>
              {showCounterfactual ? (
                <span className="inline-flex items-center gap-1.5 text-amber-600 dark:text-amber-400">
                  <span className="inline-block h-0 w-3.5 border-t-2 border-dashed border-[#d97706]" />
                  <span>{benchmarkLabel} (Same SIP dates)</span>
                  <InfoTooltip
                    label="About same-SIP counterfactual"
                    content={counterfactualExplainer}
                  />
                </span>
              ) : null}
            </div>
          </div>
        )}
      </CardContent>
    </Card>
  );
}
