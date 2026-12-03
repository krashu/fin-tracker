import { categoryColorVar } from "@/lib/categories";
import type { CategoryColor } from "@/lib/api/client";
import { cn } from "@/lib/utils";
import { CategoryIcon } from "@/components/icons/category-icons";

/**
 * Dual-signal visual anchor for a category (server-resolved ``display_color`` +
 * ``display_icon``).
 *
 * - ``badge`` (default): soft tinted 24x24 squircle using
 *   ``color-mix(in oklab, <color> 14%, transparent)`` with stroke in the category colour.
 * - ``dot``: compact 8px dot matching ``CategoryDot`` for dense 40px table rows.
 */
export function CategoryBadge({
  categoryId,
  color,
  icon,
  variant = "badge",
  className,
}: {
  categoryId: number | null;
  color?: CategoryColor | null;
  icon?: string | null;
  variant?: "badge" | "dot";
  className?: string;
}) {
  const resolvedColor = categoryColorVar(categoryId, color);
  if (variant === "dot") {
    return (
      <span
        aria-hidden
        className={cn("inline-block size-2 shrink-0 rounded-full", className)}
        style={{ backgroundColor: resolvedColor }}
      />
    );
  }
  return (
    <span
      aria-hidden
      className={cn(
        "inline-flex size-6 shrink-0 items-center justify-center rounded-md",
        className,
      )}
      style={{
        backgroundColor: `color-mix(in oklab, ${resolvedColor} 14%, transparent)`,
        color: resolvedColor,
      }}
    >
      <CategoryIcon icon={icon} className="size-3.5" />
    </span>
  );
}
