"use client";

/**
 * Add-instrument dialog (PRD §F7). Registers a scheme/ticker the user holds.
 * Currency follows the asset class, by the server's rule (`GET /instruments/asset-classes`):
 * a class with one allowed currency has no field for it, and a class that allows both
 * (fixed deposit, bond, gold, other) shows a Currency picker. Nothing here restates which
 * classes are which.
 *
 * Two fields exist to keep this form a first-class registration path rather than a
 * second-class one:
 *  • ISIN — the ONLY key AMFI NAVAll is matched on. A fund registered without one can
 *    never be auto-priced, and it is write-once server-side, so the moment to supply it
 *    is here. It used to be settable only by the CSV importer.
 *  • NAV as of — the date the price is valid for, not the moment it was typed. Shown only
 *    once a NAV is entered, because the server rejects one without the other. `max` is
 *    today, mirroring the server's future-date 422 so the browser catches it first.
 */
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { DropdownMenuItem } from "@/components/ui/dropdown-menu";
import {
  ApiError,
  createInstrument,
  listAssetClassCurrencies,
  type AssetClass,
  type Exchange,
  type InstrumentCreate,
  type PricingMode,
} from "@/lib/api/client";
import { Field, PickerButton, TextInput } from "@/components/form/fields";
import { toLocalYMD } from "@/lib/dates";
import { ASSET_CLASS_LABELS, EXCHANGE_LABELS } from "@/lib/investments";

const ASSET_CLASSES = Object.keys(ASSET_CLASS_LABELS) as AssetClass[];
const EXCHANGES = Object.keys(EXCHANGE_LABELS) as Exchange[];

// `undefined` is "Automatic": the field is left out and the server picks market where the
// class has a price feed. Only an explicit choice travels, so a server-side default change
// reaches this form without an edit here.
const PRICING_MODE_CHOICES: { value: PricingMode | undefined; label: string }[] = [
  { value: undefined, label: "Automatic (default)" },
  { value: "market", label: "Market price" },
  { value: "manual", label: "Manual valuation" },
];

export function AddInstrumentDialog({ onClose }: { onClose: () => void }) {
  const queryClient = useQueryClient();
  const [symbol, setSymbol] = useState("");
  const [name, setName] = useState("");
  const [assetClass, setAssetClass] = useState<AssetClass>("indian_mf");
  const [exchange, setExchange] = useState<Exchange>("MFCentral");
  const [isin, setIsin] = useState("");
  const [nav, setNav] = useState("");
  const today = toLocalYMD(new Date());
  const [navAsOf, setNavAsOf] = useState(today);
  const [pricingMode, setPricingMode] = useState<PricingMode | undefined>(undefined);

  const [pickedCurrency, setPickedCurrency] = useState<
    InstrumentCreate["currency"] | undefined
  >(undefined);

  // The server owns the class -> currency rule. `allowed` is empty until it loads.
  const rules = useQuery({
    queryKey: ["asset-class-currencies"],
    queryFn: listAssetClassCurrencies,
    staleTime: Infinity,
  });
  const allowed =
    rules.data?.find((r) => r.asset_class === assetClass)?.currencies ?? [];
  const currency =
    pickedCurrency !== undefined && allowed.includes(pickedCurrency)
      ? pickedCurrency
      : allowed[0];
  const navSymbol = currency === "USD" ? "$" : "₹";
  const hasNav = nav.trim() !== "";

  const mutation = useMutation({
    mutationFn: () => {
      const body: InstrumentCreate = {
        symbol: symbol.trim(),
        name: name.trim(),
        asset_class: assetClass,
        currency,
        exchange,
        // Server-normalised (trim + upper); omit when blank.
        isin: isin.trim() || null,
        // Sent verbatim as a decimal string (precision-preserving); omit when blank.
        current_nav: nav.trim() || null,
        // Only travels with a price — a date for no price is a 422.
        nav_as_of: hasNav ? navAsOf : null,
        ...(pricingMode ? { pricing_mode: pricingMode } : {}),
      };
      return createInstrument(body);
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["instruments"] });
      onClose();
    },
  });

  const canSubmit =
    symbol.trim() !== "" &&
    name.trim() !== "" &&
    currency !== undefined &&
    !mutation.isPending;

  return (
    <Dialog open onOpenChange={(open) => (open ? null : onClose())}>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>Add instrument</DialogTitle>
          <DialogDescription className="sr-only">
            Register a mutual fund or stock you hold.
          </DialogDescription>
        </DialogHeader>

        <div className="grid gap-3">
          <div className="grid grid-cols-2 gap-3">
            <Field label="Symbol">
              {/* A scheme handle or ticker — NOT an ISIN. The old placeholder was an
                  ISIN, which steered the value into the wrong field and left the fund
                  unmatchable to AMFI. */}
              <TextInput
                value={symbol}
                onChange={setSymbol}
                placeholder="HDFCNIFTY / AAPL"
                maxLength={64}
              />
            </Field>
            <Field label="Asset class">
              <PickerButton label={ASSET_CLASS_LABELS[assetClass]}>
                {ASSET_CLASSES.map((a) => (
                  <DropdownMenuItem
                    key={a}
                    onSelect={() => {
                      setAssetClass(a);
                      if (a === "us_equity" || a === "us_etf") {
                        if (exchange !== "NASDAQ" && exchange !== "NYSE") {
                          setExchange("NASDAQ");
                        }
                      } else if (a === "indian_equity") {
                        if (exchange !== "NSE" && exchange !== "BSE") {
                          setExchange("NSE");
                        }
                      } else if (a === "indian_mf") {
                        setExchange("MFCentral");
                      }
                    }}
                  >
                    {ASSET_CLASS_LABELS[a]}
                  </DropdownMenuItem>
                ))}
              </PickerButton>
            </Field>
          </div>

          {allowed.length > 1 ? (
            <Field label="Currency">
              <PickerButton label={currency ?? ""}>
                {allowed.map((c) => (
                  <DropdownMenuItem key={c} onSelect={() => setPickedCurrency(c)}>
                    {c}
                  </DropdownMenuItem>
                ))}
              </PickerButton>
            </Field>
          ) : null}
          {rules.isError ? (
            <p className="text-[11.5px] text-neg">Couldn’t load currencies.</p>
          ) : null}

          <Field label="Name">
            <TextInput
              value={name}
              onChange={setName}
              placeholder="e.g. Nifty 50 Index Fund Direct Growth"
              maxLength={256}
            />
          </Field>

          <div className="flex flex-col gap-1.5">
            <Field label="ISIN (optional)">
              <TextInput
                value={isin}
                onChange={setIsin}
                placeholder="INF209KA12Z1"
                maxLength={12}
                autoCapitalize="characters"
                spellCheck={false}
              />
            </Field>
            <p className="text-[11px] leading-snug text-muted-foreground">
              12 characters, from the AMC or broker statement. It’s the only key
              Indian-MF NAVs are matched on — without it this fund stays hand-priced,
              and it can’t be changed after saving.
            </p>
          </div>

          <div className="grid grid-cols-2 gap-3">
            <Field label="Exchange">
              <PickerButton label={EXCHANGE_LABELS[exchange]}>
                {EXCHANGES.map((e) => (
                  <DropdownMenuItem key={e} onSelect={() => setExchange(e)}>
                    {EXCHANGE_LABELS[e]}
                  </DropdownMenuItem>
                ))}
              </PickerButton>
            </Field>
            <Field label={`Current NAV (${navSymbol}, optional)`}>
              <TextInput
                value={nav}
                onChange={setNav}
                placeholder="0.0000"
                inputMode="decimal"
                type="number"
                step="0.0001"
                min="0"
              />
            </Field>
          </div>

          <Field label="Pricing">
            <PickerButton
              label={
                PRICING_MODE_CHOICES.find((c) => c.value === pricingMode)?.label ?? ""
              }
            >
              {PRICING_MODE_CHOICES.map((c) => (
                <DropdownMenuItem
                  key={c.label}
                  onSelect={() => setPricingMode(c.value)}
                >
                  {c.label}
                </DropdownMenuItem>
              ))}
            </PickerButton>
          </Field>

          {/* Only once there's a price to date. `max` mirrors the server's future-date
              422 so the picker refuses it before the round-trip. */}
          {hasNav ? (
            <Field label="NAV as of">
              <input
                type="date"
                value={navAsOf}
                max={today}
                onChange={(e) => setNavAsOf(e.target.value)}
                className="w-full rounded-md border border-border bg-background px-2.5 py-2 text-[12.5px] text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
              />
            </Field>
          ) : null}
        </div>

        {mutation.isError ? (
          <p className="text-[12px] text-neg">
            {mutation.error instanceof ApiError
              ? mutation.error.detail
              : "Couldn’t save — try again."}
          </p>
        ) : null}

        <DialogFooter>
          <Button
            type="button"
            variant="ghost"
            className="h-8 px-3 text-[12.5px]"
            onClick={onClose}
            disabled={mutation.isPending}
          >
            Cancel
          </Button>
          <Button
            type="button"
            className="h-8 px-3 text-[12.5px]"
            onClick={() => mutation.mutate()}
            disabled={!canSubmit}
          >
            {mutation.isPending ? "Adding…" : "Add"}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
