import type { SVGProps } from "react";

export const DEFAULT_CATEGORY_ICON = "tag" as const;

export const CATEGORY_ICON_SLUGS = [
  "utensils",
  "coffee",
  "shopping-bag",
  "home",
  "zap",
  "car",
  "plane",
  "heart-pulse",
  "dumbbell",
  "play",
  "sparkles",
  "gift",
  "book-open",
  "shield",
  "landmark",
  "trending-up",
  "percent",
  "briefcase",
  "laptop",
  "receipt",
  "banknote",
  "coins",
  "wallet",
  "credit-card",
  "smartphone",
  "repeat",
  "users",
  "tag",
] as const;

export type CategoryIconSlug = (typeof CATEGORY_ICON_SLUGS)[number];

export const CATEGORY_ICON_LABELS: Record<CategoryIconSlug, string> = {
  utensils: "Food & dining",
  coffee: "Coffee & cafe",
  "shopping-bag": "Shopping",
  home: "Home & rent",
  zap: "Utilities",
  car: "Transport",
  plane: "Travel",
  "heart-pulse": "Healthcare",
  dumbbell: "Fitness",
  play: "Entertainment",
  sparkles: "Personal care",
  gift: "Gifts & family",
  "book-open": "Education",
  shield: "Insurance & security",
  landmark: "Taxes & banking",
  "trending-up": "Investments",
  percent: "Cashback & rates",
  briefcase: "Work & salary",
  laptop: "Freelance & tech",
  receipt: "Bills & refunds",
  banknote: "Cash & maturity",
  coins: "Savings & coins",
  wallet: "Wallet",
  "credit-card": "Cards & fees",
  smartphone: "Phone & apps",
  repeat: "Subscriptions",
  users: "People & household",
  tag: "General",
};

function renderIconPaths(slug: CategoryIconSlug) {
  switch (slug) {
    case "utensils":
      return (
        <>
          <path d="M4.5 2.5v5a2 2 0 0 0 2 2v0a2 2 0 0 0 2-2v-5" />
          <path d="M6.5 2.5v11" />
          <path d="M11.5 2.5v11" />
          <path d="M11.5 2.5c1.5 0 2 1.5 2 3.5v2h-2" />
        </>
      );
    case "coffee":
      return (
        <>
          <path d="M3 7h8v4a3.5 3.5 0 0 1-3.5 3.5h-1A3.5 3.5 0 0 1 3 11V7Z" />
          <path d="M11 8h1.5a1.5 1.5 0 0 1 0 3H11" />
          <path d="M5.5 3.5v1.5M8 3v2" />
        </>
      );
    case "shopping-bag":
      return (
        <>
          <path d="M3.5 5.5h9l-.8 8H4.3l-.8-8Z" />
          <path d="M6 5.5V4a2 2 0 0 1 4 0v1.5" />
        </>
      );
    case "home":
      return (
        <>
          <path d="M2.5 7.5 8 3l5.5 4.5" />
          <path d="M4 6.5V13a.5.5 0 0 0 .5.5h7a.5.5 0 0 0 .5-.5V6.5" />
          <path d="M6.5 13.5V9.5h3v4" />
        </>
      );
    case "zap":
      return <path d="M9 2 4 9h4l-1 5 5-7H8l1-5Z" />;
    case "car":
      return (
        <>
          <path d="M3 9.5 4.5 5h7L13 9.5" />
          <path d="M2.5 9.5h11v3h-11v-3Z" />
          <circle cx="4.7" cy="12.5" r="1" />
          <circle cx="11.3" cy="12.5" r="1" />
        </>
      );
    case "plane":
      return (
        <path d="M13.5 2.5 9.5 6.5l2 6.5-1.5 1.5L7.2 8.8 4.5 11.5l.3 2-1 .8L2.8 12l-2.3-1 .8-1 2 .3L6 7.6.3 4.8 1.8 3.3l6.5 2L12.3 1.3a.8.8 0 0 1 1.2 1.2Z" />
      );
    case "heart-pulse":
      return (
        <>
          <path d="M8 13.5S2.5 9.8 2.5 6A3 3 0 0 1 8 4.2 3 3 0 0 1 13.5 6c0 3.8-5.5 7.5-5.5 7.5Z" />
          <path d="M4.5 7.5H6l1-2 1.8 3.5 1-1.5h1.7" />
        </>
      );
    case "dumbbell":
      return (
        <>
          <path d="M5 8h6" />
          <path d="M3.5 5.5v5M5 4.5v7M11 4.5v7M12.5 5.5v5" />
          <path d="M2 7v2M14 7v2" />
        </>
      );
    case "play":
      return (
        <>
          <circle cx="8" cy="8" r="5.5" />
          <path d="M6.8 5.6 10.8 8l-4 2.4V5.6Z" />
        </>
      );
    case "sparkles":
      return (
        <>
          <path d="M8 2.5 9 5.8 12.2 6.8 9 7.8 8 11 7 7.8 3.8 6.8 7 5.8 8 2.5Z" />
          <path d="M12.5 10.5v2M11.5 11.5h2M3.5 2.5v2M2.5 3.5h2" />
        </>
      );
    case "gift":
      return (
        <>
          <rect x="2.5" y="6" width="11" height="2.5" rx="0.5" />
          <path d="M3.5 8.5V13a.5.5 0 0 0 .5.5h8a.5.5 0 0 0 .5-.5V8.5" />
          <path d="M8 6v7.5" />
          <path d="M8 6c-1.5 0-2.5-.8-2.5-1.8a1.2 1.2 0 0 1 2.4-.2L8 6Zm0 0c1.5 0 2.5-.8 2.5-1.8a1.2 1.2 0 0 0-2.4-.2L8 6Z" />
        </>
      );
    case "book-open":
      return (
        <>
          <path d="M2.5 3.5h4a1.5 1.5 0 0 1 1.5 1.5v8a1 1 0 0 0-1-1h-4.5v-8.5Z" />
          <path d="M13.5 3.5h-4A1.5 1.5 0 0 0 8 5v8a1 1 0 0 1 1-1h4.5v-8.5Z" />
        </>
      );
    case "shield":
      return (
        <>
          <path d="M8 2.5 13 4.5v3.8c0 2.8-2.1 4.6-5 5.4-2.9-.8-5-2.6-5-5.4V4.5l5-2Z" />
          <path d="m6 8.2 1.4 1.4 2.8-2.8" />
        </>
      );
    case "landmark":
      return (
        <>
          <path d="M2.5 6 8 2.5 13.5 6H2.5Z" />
          <path d="M4 6v5.5M6.7 6v5.5M9.3 6v5.5M12 6v5.5" />
          <path d="M2.5 13h11" />
        </>
      );
    case "trending-up":
      return (
        <>
          <path d="m2.5 11.5 3.8-3.8 2.5 2.5 4.7-5.2" />
          <path d="M10.5 5h3v3" />
        </>
      );
    case "percent":
      return (
        <>
          <path d="M12 4 4 12" />
          <circle cx="5" cy="5" r="1.2" />
          <circle cx="11" cy="11" r="1.2" />
        </>
      );
    case "briefcase":
      return (
        <>
          <rect x="2.5" y="5.5" width="11" height="7.5" rx="1" />
          <path d="M6 5.5V4a1 1 0 0 1 1-1h2a1 1 0 0 1 1 1v1.5" />
          <path d="M2.5 8.8h11" />
        </>
      );
    case "laptop":
      return (
        <>
          <rect x="3" y="3.5" width="10" height="7" rx="0.8" />
          <path d="M1.8 12.5h12.4" />
        </>
      );
    case "receipt":
      return (
        <>
          <path d="M3.5 2.5h9v11l-1.5-1-1.5 1-1.5-1-1.5 1-1.5-1-1.5 1v-11Z" />
          <path d="M5.5 5.5h5M5.5 8h5M5.5 10.5h3" />
        </>
      );
    case "banknote":
      return (
        <>
          <rect x="2" y="4" width="12" height="8" rx="1" />
          <circle cx="8" cy="8" r="1.8" />
          <path d="M4 6.5v3M12 6.5v3" />
        </>
      );
    case "coins":
      return (
        <>
          <ellipse cx="6.5" cy="5.5" rx="3.5" ry="1.5" />
          <path d="M3 5.5v4c0 .8 1.6 1.5 3.5 1.5s3.5-.7 3.5-1.5v-4" />
          <path d="M9.5 8c2 0 3.5.7 3.5 1.5s-1.5 1.5-3.5 1.5" />
          <path d="M13 9.5v2.5c0 .7-1.2 1.3-2.8 1.5" />
        </>
      );
    case "wallet":
      return (
        <>
          <path d="M3 4.5h9.5a1 1 0 0 1 1 1v6.5a1 1 0 0 1-1 1H3.5A1.5 1.5 0 0 1 2 11.5V5.5a1 1 0 0 1 1-1Z" />
          <path d="M10.5 8.5h3v2h-3a1 1 0 0 1 0-2Z" />
        </>
      );
    case "credit-card":
      return (
        <>
          <rect x="2" y="3.5" width="12" height="9" rx="1" />
          <path d="M2 6.5h12M4.5 9.8h2.5" />
        </>
      );
    case "smartphone":
      return (
        <>
          <rect x="4.5" y="2" width="7" height="12" rx="1" />
          <path d="M7.5 11.8h1" />
        </>
      );
    case "repeat":
      return (
        <>
          <path d="m11.5 3 2 2-2 2" />
          <path d="M3.5 8V6.5a1.5 1.5 0 0 1 1.5-1.5h8.5" />
          <path d="m4.5 13-2-2 2-2" />
          <path d="M12.5 8v1.5A1.5 1.5 0 0 1 11 11H2.5" />
        </>
      );
    case "users":
      return (
        <>
          <circle cx="6" cy="5.5" r="2" />
          <path d="M2.5 13a3.5 3.5 0 0 1 7 0" />
          <circle cx="11" cy="6" r="1.5" />
          <path d="M10.8 13h2.7a2.5 2.5 0 0 0-2.5-2.5" />
        </>
      );
    case "tag":
    default:
      return (
        <>
          <path d="M2.5 7.5V3a.5.5 0 0 1 .5-.5h4.5L13.5 8.5l-5 5-6-6Z" />
          <circle cx="5.2" cy="5.2" r="0.8" />
        </>
      );
  }
}

export function isCategoryIconSlug(value: string | null | undefined): value is CategoryIconSlug {
  if (!value) return false;
  return (CATEGORY_ICON_SLUGS as readonly string[]).includes(value);
}

export function CategoryIcon({
  icon,
  ...props
}: SVGProps<SVGSVGElement> & { icon?: string | null }) {
  const slug: CategoryIconSlug = isCategoryIconSlug(icon) ? icon : DEFAULT_CATEGORY_ICON;
  return (
    <svg
      aria-hidden="true"
      {...props}
      viewBox="0 0 16 16"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.5"
      strokeLinecap="round"
      strokeLinejoin="round"
    >
      {renderIconPaths(slug)}
    </svg>
  );
}
