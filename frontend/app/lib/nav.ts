import type { Tab } from "@/app/types";
import { TAB_TITLES } from "@/app/lib/constants";

export interface SidebarSection { label: string; tabs: Tab[] }

/**
 * The sidebar, and the only list of it.
 *
 * Roles & Permissions used to keep a second copy of every tab with its own
 * labels and its own grouping, so the two drifted: tabs that no longer existed
 * were still offered there, and new ones could not be granted at all. Both the
 * sidebar and the permission editor read this.
 */
// Sections follow the garment lifecycle: Buy → Make → Sell
export const SIDEBAR_SECTIONS: SidebarSection[] = [
  { label: "Overview",    tabs: ["dashboard", "analytics"] },
  { label: "Buy",         tabs: ["suppliers", "purchase_orders", "purchase_bills", "raw_cloth", "readymade_stock"] },
  { label: "Make",        tabs: ["cutting", "stitching", "karigars", "finished_products", "product_sets", "customer_bills"] },
  { label: "Sell",        tabs: ["buyers", "quotations", "sales_orders", "credit", "returns"] },
  { label: "Stock",       tabs: ["stock_adjustments", "stock_transfers", "reorder_points"] },
  { label: "Finance",     tabs: ["expenses", "reports", "ledger"] },
  { label: "Admin",       tabs: ["item_types", "employees", "warehouses", "roles", "audit_log", "settings"] },
  { label: "System",      tabs: ["notifications"] },
];

/** Tabs a custom role can be given, in sidebar order. Roles and Settings are
 *  not on it: handing out the keys to the keys is how a lockout happens. */
export const GRANTABLE_TABS: { key: Tab; label: string; group: string }[] =
  SIDEBAR_SECTIONS.flatMap(s =>
    s.tabs
      .filter(t => t !== "roles" && t !== "settings")
      .map(t => ({ key: t, label: TAB_TITLES[t] ?? t, group: s.label })));
