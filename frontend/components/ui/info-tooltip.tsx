"use client";

import type { ReactNode } from "react";

import { IconInfo } from "@/components/icons";
import {
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from "@/components/ui/tooltip";
import { cn } from "@/lib/utils";

/** Compact accessible `(i)` info icon wrapped in its own TooltipProvider so it
 *  works seamlessly inside isolated unit tests as well as the main app shell. */
export function InfoTooltip({
  content,
  label = "More information",
  className,
}: {
  content: ReactNode;
  label?: string;
  className?: string;
}) {
  return (
    <TooltipProvider delayDuration={150}>
      <Tooltip>
        <TooltipTrigger asChild>
          <button
            type="button"
            aria-label={label}
            className={cn(
              "inline-flex items-center justify-center rounded-full text-muted-foreground/80 hover:text-foreground transition-colors cursor-help align-middle focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring",
              className,
            )}
          >
            <IconInfo className="size-3.5" />
          </button>
        </TooltipTrigger>
        <TooltipContent
          side="top"
          className="max-w-[260px] text-left leading-relaxed font-normal normal-case tracking-normal"
        >
          {content}
        </TooltipContent>
      </Tooltip>
    </TooltipProvider>
  );
}
