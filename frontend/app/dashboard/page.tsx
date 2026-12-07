/**
 * /dashboard — the Financial Overview home (PRD §F8 view 1 + view 4) and the
 * app's landing route. The data-driven bands live in the `Overview` client
 * island; global chrome (TopBar + persistent Sidebar) comes from `AppShell` in
 * app/layout.tsx. The net-worth hero is the page's headline, so there's no
 * separate PageHeader here. `PriceStatusBanner` shows price-feed problems and, by reading the
 * sync status, reloads the overview when the boot catch-up lands after the first render.
 * There is no refresh button on this page, so it also says "Updating prices…" while a run
 * is going.
 */
import { PriceStatusBanner } from "@/components/price-status-banner";
import { Overview } from "./overview";

export default function DashboardPage() {
  return (
    <div className="mx-auto" style={{ maxWidth: 1240, padding: "36px 24px 40px" }}>
      <PriceStatusBanner showUpdating />
      <Overview />
    </div>
  );
}
