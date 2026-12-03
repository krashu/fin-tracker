import { http, HttpResponse } from "msw";
import { describe, expect, it, vi } from "vitest";
import { CategoriesManager } from "./categories-manager";
import { renderWithProviders, screen, waitFor, within } from "@/tests/helpers/test-utils";
import { server } from "@/tests/mocks/server";
import { buildCategory } from "@/tests/helpers/factories";
import type { CategoryCreate, CategoryUpdate } from "@/lib/api/client";

describe("CategoriesManager (app/settings/categories/categories-manager.tsx)", () => {
  const initialCategories = [
    buildCategory({ id: 1, name: "Food & Dining", kind: "spend", parent_id: null, color: "#ef4444" }),
    buildCategory({ id: 2, name: "Groceries", kind: "spend", parent_id: 1, color: null }),
    buildCategory({ id: 3, name: "Salary", kind: "income", parent_id: null, color: "#22c55e" }),
  ];

  it("renders category hierarchy and counts", async () => {
    server.use(
      http.get("*/api/v1/categories", () => {
        return HttpResponse.json(initialCategories);
      }),
    );

    renderWithProviders(<CategoriesManager />);

    expect(await screen.findByText("3 categories")).toBeInTheDocument();
    expect(screen.getByText(/2 parent categories · 1 subcategories/)).toBeInTheDocument();
    expect(screen.getByText("Food & Dining")).toBeInTheDocument();
    expect(screen.getByText("Groceries")).toBeInTheDocument();
    expect(screen.getByText("Salary")).toBeInTheDocument();
  });

  it("creates a new root category and invalidates caches", async () => {
    let createdPayload: CategoryCreate | null = null;

    server.use(
      http.get("*/api/v1/categories", () => {
        return HttpResponse.json(initialCategories);
      }),
      http.post("*/api/v1/categories", async ({ request }) => {
        createdPayload = (await request.json()) as CategoryCreate;
        return HttpResponse.json({
          id: 50,
          name: createdPayload.name,
          kind: createdPayload.kind ?? "spend",
          is_seeded: false,
          archived_at: null,
          color: createdPayload.color ?? null,
          display_color: createdPayload.color ?? "#3b82f6",
          parent_id: createdPayload.parent_id ?? null,
          role: null,
          nature: createdPayload.nature ?? "variable",
          effective_nature: createdPayload.nature ?? "variable",
          icon: createdPayload.icon ?? null,
          display_icon: createdPayload.icon ?? "tag",
        });
      }),
    );

    const { user, queryClient } = renderWithProviders(<CategoriesManager />);
    const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");

    // Click "New category"
    const newBtn = await screen.findByRole("button", { name: "New category" });
    await user.click(newBtn);

    expect(screen.getByRole("heading", { name: "New category" })).toBeInTheDocument();

    const nameInput = screen.getByPlaceholderText("e.g. Food & Dining");
    await user.type(nameInput, "Entertainment");
    expect(screen.getByText("A palette color is assigned when you save.")).toBeInTheDocument();

    const saveBtn = screen.getByRole("button", { name: "Create" });
    await user.click(saveBtn);

    await waitFor(() => {
      expect(createdPayload).not.toBeNull();
    });

    expect(createdPayload).toMatchObject({
      name: "Entertainment",
      kind: "spend",
      parent_id: null,
    });
    expect(createdPayload).not.toHaveProperty("color");

    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["categories"] });
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["dashboards"] });
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["rules"] });
  });

  it("creates a subcategory under an existing parent", async () => {
    let createdPayload: CategoryCreate | null = null;

    server.use(
      http.get("*/api/v1/categories", () => {
        return HttpResponse.json(initialCategories);
      }),
      http.post("*/api/v1/categories", async ({ request }) => {
        createdPayload = (await request.json()) as CategoryCreate;
        return HttpResponse.json({
          id: 51,
          name: createdPayload.name,
          kind: createdPayload.kind ?? "spend",
          is_seeded: false,
          archived_at: null,
          color: null,
          display_color: "#ef4444",
          parent_id: createdPayload.parent_id ?? null,
          role: null,
          nature: createdPayload.nature ?? null,
          effective_nature: createdPayload.nature ?? "variable",
          icon: createdPayload.icon ?? null,
          display_icon: createdPayload.icon ?? "utensils",
        });
      }),
    );

    const { user } = renderWithProviders(<CategoriesManager />);

    // Find the add subcategory button for "Food & Dining"
    const addSubBtn = await screen.findByRole("button", {
      name: "Add subcategory to Food & Dining",
    });
    await user.click(addSubBtn);

    const nameInput = screen.getByPlaceholderText("e.g. Groceries");
    await user.type(nameInput, "Restaurants");

    const saveBtn = screen.getByRole("button", { name: "Create" });
    await user.click(saveBtn);

    await waitFor(() => {
      expect(createdPayload).not.toBeNull();
    });

    expect(createdPayload).toMatchObject({
      name: "Restaurants",
      kind: "spend",
      parent_id: 1,
    });
    // ADR-0012 rule 7: a new subcategory defaults to NULL colour (inherits).
    expect(createdPayload).not.toHaveProperty("color");
  });

  it("offers no archive and no rename on the fallback (ADR-0012 rule 8)", async () => {
    server.use(
      http.get("*/api/v1/categories", () => {
        return HttpResponse.json([
          ...initialCategories,
          buildCategory({ id: 9, name: "Other", kind: "spend", role: "fallback" }),
        ]);
      }),
    );

    const { user } = renderWithProviders(<CategoriesManager />);

    // Food & Dining is archivable; the fallback is not, and renders no button.
    expect(
      await screen.findByRole("button", { name: "Archive Food & Dining" }),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Archive Other" })).toBeNull();

    await user.click(screen.getByRole("button", { name: "Edit Other" }));
    expect(screen.getByDisplayValue("Other")).toBeDisabled();
    expect(screen.getByText(/can.t be renamed/)).toBeInTheDocument();
    // Colour stays editable; reparenting does not exist for it.
    expect(screen.queryByRole("button", { name: "No custom color" })).toBeNull();
    expect((await screen.findAllByRole("button", { name: /^Color #/ }))[0]).toBeEnabled();
    expect(screen.queryByText("None (Top-level parent category)")).toBeNull();
  });

  it("offers the server's palette as swatches", async () => {
    server.use(
      http.get("*/api/v1/categories/palette", () =>
        HttpResponse.json({ colors: ["#111111", "#222222"] }),
      ),
    );
    const { user } = renderWithProviders(<CategoriesManager />);
    await user.click(await screen.findByRole("button", { name: "New category" }));

    expect(
      (await screen.findAllByRole("button", { name: /^Color #/ })).map((b) =>
        b.getAttribute("aria-label"),
      ),
    ).toEqual(["Color #111111", "Color #222222"]);
  });

  it("says when the palette cannot load", async () => {
    server.use(
      http.get("*/api/v1/categories/palette", () => new HttpResponse(null, { status: 500 })),
    );
    const { user } = renderWithProviders(<CategoriesManager />);
    await user.click(await screen.findByRole("button", { name: "New category" }));

    expect(await screen.findByText("Couldn’t load the color palette.")).toBeInTheDocument();
  });

  it("soft-deletes category and invalidates rule memory (ADR-0012)", async () => {
    let deletedId: number | null = null;

    server.use(
      http.get("*/api/v1/categories", () => {
        return HttpResponse.json(initialCategories);
      }),
      http.delete("*/api/v1/categories/:id", ({ params }) => {
        deletedId = Number(params.id);
        return new HttpResponse(null, { status: 204 });
      }),
    );

    const { user, queryClient } = renderWithProviders(<CategoriesManager />);
    const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");

    // Click archive button on Salary category row
    const archiveBtn = await screen.findByRole("button", {
      name: "Archive Salary",
    });
    await user.click(archiveBtn);

    // Confirm dialog
    expect(
      screen.getByRole("heading", { name: "Archive Salary?" }),
    ).toBeInTheDocument();

    const confirmBtn = screen.getByRole("button", { name: "Archive" });
    await user.click(confirmBtn);

    await waitFor(() => {
      expect(deletedId).toBe(3);
    });

    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["categories"] });
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["dashboards"] });
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["rules"] });
  });

  describe("archive with reassign (ADR-0012 rule 10)", () => {
    const withOther = [
      ...initialCategories,
      buildCategory({ id: 4, name: "Other", kind: "spend", parent_id: null, color: "#888888" }),
    ];

    async function openArchiveFoodDialog() {
      const view = renderWithProviders(<CategoriesManager />);
      await view.user.click(
        await screen.findByRole("button", { name: "Archive Food & Dining" }),
      );
      return view;
    }

    it("archives with reassign and moves the transactions to the picked category", async () => {
      let deleteUrl: URL | null = null;
      server.use(
        http.get("*/api/v1/categories", () => HttpResponse.json(withOther)),
        http.delete("*/api/v1/categories/:id", ({ request }) => {
          deleteUrl = new URL(request.url);
          return new HttpResponse(null, { status: 204 });
        }),
      );
      const { user, queryClient } = await openArchiveFoodDialog();
      const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");

      await user.click(screen.getByRole("button", { name: /Don't move them/ }));
      await user.click(await screen.findByRole("option", { name: /Other/ }));
      await user.click(screen.getByRole("button", { name: "Archive" }));

      await waitFor(() => expect(deleteUrl).not.toBeNull());
      expect(deleteUrl!.pathname).toMatch(/\/categories\/1$/);
      expect(deleteUrl!.searchParams.get("reassign_to")).toBe("4");
      expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["transactions"] });
      expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["categories"] });
      expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["rules"] });
    });

    it("offers only live same-kind categories outside the archived family as targets", async () => {
      server.use(http.get("*/api/v1/categories", () => HttpResponse.json(withOther)));
      const { user } = await openArchiveFoodDialog();

      await user.click(screen.getByRole("button", { name: /Don't move them/ }));
      const names = (await screen.findAllByRole("option")).map((o) => o.textContent);

      expect(names.some((n) => n?.includes("Other"))).toBe(true);
      expect(names.some((n) => n?.includes("Food & Dining"))).toBe(false);
      expect(names.some((n) => n?.includes("Groceries"))).toBe(false);
      expect(names.some((n) => n?.includes("Salary"))).toBe(false);
    });

    it("sends no reassign_to by default", async () => {
      let deleteUrl: URL | null = null;
      server.use(
        http.get("*/api/v1/categories", () => HttpResponse.json(withOther)),
        http.delete("*/api/v1/categories/:id", ({ request }) => {
          deleteUrl = new URL(request.url);
          return new HttpResponse(null, { status: 204 });
        }),
      );
      const { user } = await openArchiveFoodDialog();

      await user.click(screen.getByRole("button", { name: "Archive" }));

      await waitFor(() => expect(deleteUrl).not.toBeNull());
      expect(deleteUrl!.searchParams.has("reassign_to")).toBe(false);
    });
  });

  describe("taxonomy classification, stats, icons & merge", () => {
    const richCategories = [
      buildCategory({
        id: 1,
        name: "Food & Dining",
        kind: "spend",
        is_seeded: true,
        nature: "variable",
        effective_nature: "variable",
        icon: "utensils",
        display_icon: "utensils",
        txn_count: 14,
        direct_txn_count: 14,
        trailing_12m_avg_paise: 120000,
        rule_count: 4,
      }),
      buildCategory({
        id: 2,
        name: "Housing & Utilities",
        kind: "spend",
        is_seeded: true,
        nature: "fixed",
        effective_nature: "fixed",
        icon: "home",
        display_icon: "home",
        txn_count: 3,
        trailing_12m_avg_paise: 2500000,
      }),
      buildCategory({
        id: 3,
        name: "Family & Education",
        kind: "spend",
        is_seeded: true,
        nature: "variable",
        effective_nature: "variable",
        icon: "gift",
        display_icon: "gift",
      }),
      buildCategory({
        id: 4,
        name: "Parents & Family",
        kind: "spend",
        is_seeded: true,
        parent_id: 3,
        color: null,
        nature: "fixed",
        effective_nature: "fixed",
        icon: null,
        display_icon: "gift",
      }),
      buildCategory({
        id: 5,
        name: "Investments & Savings",
        kind: "spend",
        is_seeded: true,
        role: "investment_transfer",
        nature: "excluded",
        effective_nature: "excluded",
        icon: "trending-up",
        display_icon: "trending-up",
      }),
      buildCategory({
        id: 6,
        name: "Cashback",
        kind: "spend",
        is_seeded: true,
        role: "cashback",
        nature: "variable",
        effective_nature: "variable",
      }),
      buildCategory({
        id: 7,
        name: "Other",
        kind: "spend",
        is_seeded: true,
        role: "fallback",
        nature: "variable",
        effective_nature: "variable",
      }),
      buildCategory({
        id: 8,
        name: "Salary & Bonus",
        kind: "income",
        is_seeded: true,
        nature: null,
        effective_nature: null,
        icon: "briefcase",
        display_icon: "briefcase",
        txn_count: 5,
        trailing_12m_avg_paise: 5000000,
      }),
      buildCategory({
        id: 9,
        name: "Redemptions & Maturities",
        kind: "income",
        is_seeded: true,
        nature: "excluded",
        effective_nature: "excluded",
        icon: "banknote",
        display_icon: "banknote",
      }),
    ];

    it("renders exception-only pills (Fixed/Excluded, none on Variable), clickable links, and kind/nature filters", async () => {
      server.use(http.get("*/api/v1/categories", () => HttpResponse.json(richCategories)));
      const { user } = renderWithProviders(<CategoriesManager />);

      expect(await screen.findByText("Food & Dining")).toBeInTheDocument();
      // Legacy "default" badge is no longer shown on rows
      expect(screen.queryByText("default")).toBeNull();

      // Only the Fixed (Housing & Parents override) and Excluded (Investments & Redemptions) pills render
      expect(screen.getAllByText("Fixed", { selector: "span" })).toHaveLength(2);
      expect(screen.getAllByText("Excluded", { selector: "span" })).toHaveLength(2);
      // "Variable" appears only on the filter button, never as a row badge
      expect(screen.queryByText("Variable", { selector: "span" })).toBeNull();

      // Clickable stats deep-links
      const spendLink = screen.getByRole("link", { name: "14 txns →" });
      expect(spendLink).toHaveAttribute("href", "/expenses?category=1");
      const incLink = screen.getByRole("link", { name: "5 txns →" });
      expect(incLink).toHaveAttribute("href", "/expenses?type=income&category=8");

      // Kind toggle filters sections
      await user.click(screen.getByRole("button", { name: "Income" }));
      expect(screen.queryByText("Food & Dining")).toBeNull();
      expect(screen.getByText("Salary & Bonus")).toBeInTheDocument();
      expect(screen.getByText("Redemptions & Maturities")).toBeInTheDocument();

      await user.click(screen.getByRole("button", { name: "Spend" }));
      expect(screen.queryByText("Salary & Bonus")).toBeNull();
      expect(screen.getByText("Housing & Utilities")).toBeInTheDocument();

      // Nature filter preserves Fixed parent + Fixed overriding child
      await user.click(screen.getByRole("button", { name: "Fixed" }));
      expect(screen.getByText("Housing & Utilities")).toBeInTheDocument();
      expect(screen.getByText("Parents & Family")).toBeInTheDocument();
      expect(screen.queryByText("Food & Dining")).toBeNull();
      expect(screen.queryByText("Investments & Savings")).toBeNull();
    });

    it("supports Icon & Nature selection in CategoryFormDialog and shows default note on Edit", async () => {
      let sentBody: CategoryCreate | null = null;
      server.use(
        http.get("*/api/v1/categories", () => HttpResponse.json(richCategories)),
        http.post("*/api/v1/categories", async ({ request }) => {
          sentBody = (await request.json()) as CategoryCreate;
          return HttpResponse.json(
            buildCategory({
              id: 99,
              name: sentBody.name,
              kind: sentBody.kind ?? "spend",
              nature: sentBody.nature ?? "variable",
              icon: sentBody.icon ?? "tag",
            }),
          );
        }),
      );

      const { user } = renderWithProviders(<CategoriesManager />);

      // Verify demoted "Default category" note inside Edit dialog
      await user.click(await screen.findByRole("button", { name: "Edit Food & Dining" }));
      expect(screen.getByText(/Default category ·/)).toBeInTheDocument();
      await user.click(screen.getByRole("button", { name: "Cancel" }));

      // Create with Fixed nature + car icon
      await user.click(screen.getByRole("button", { name: "New category" }));
      await user.type(screen.getByPlaceholderText("e.g. Food & Dining"), "Car Care");
      await user.click(screen.getByRole("button", { name: /^Fixed/ }));
      await user.click(screen.getByRole("button", { name: "Icon car" }));
      await user.click(screen.getByRole("button", { name: "Create" }));

      await waitFor(() => expect(sentBody).not.toBeNull());
      expect(sentBody).toMatchObject({
        name: "Car Care",
        kind: "spend",
        nature: "fixed",
        icon: "car",
      });
    });

    it("opens MergeCategoryDialog with live preview and submits merge payload", async () => {
      let mergeBody: { target_category_id: number; merge_children?: boolean } | null = null;
      const mergeParent = buildCategory({
        id: 20,
        name: "Old Dining",
        kind: "spend",
        txn_count: 8,
        direct_txn_count: 5,
        rule_count: 3,
        direct_rule_count: 2,
      });
      const mergeChild = buildCategory({
        id: 21,
        name: "Old Cafes",
        kind: "spend",
        parent_id: 20,
        color: null,
        txn_count: 3,
        rule_count: 1,
      });
      const dataset = [...richCategories, mergeParent, mergeChild];

      server.use(
        http.get("*/api/v1/categories", () => HttpResponse.json(dataset)),
        http.post("*/api/v1/categories/:id/merge", async ({ request }) => {
          mergeBody = (await request.json()) as {
            target_category_id: number;
            merge_children?: boolean;
          };
          return HttpResponse.json({
            source_category_id: 20,
            target_category_id: mergeBody.target_category_id,
            archived_category_ids: [20, 21],
            reparented_child_ids: [],
            moved_transaction_count: 8,
            moved_pre_link_count: 0,
            merged_rule_count: 3,
          });
        }),
      );

      const { user, queryClient } = renderWithProviders(<CategoriesManager />);
      const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");

      // Protected fallback/cashback hide Merge; Investments & Savings allows Merge & Archive
      expect(await screen.findByRole("button", { name: "Merge Investments & Savings" })).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Archive Investments & Savings" })).toBeInTheDocument();
      expect(screen.queryByRole("button", { name: "Merge Cashback" })).toBeNull();
      expect(screen.queryByRole("button", { name: "Merge Other" })).toBeNull();

      await user.click(screen.getByRole("button", { name: "Merge Old Dining" }));
      expect(screen.getByRole("heading", { name: "Merge Old Dining" })).toBeInTheDocument();
      expect(screen.getByText(/Merge impact preview/)).toBeInTheDocument();
      expect(
        screen.getByText(
          (_, el) =>
            el?.tagName === "P" &&
            /8 transactions and 3 auto-tag rules will move/.test(el.textContent ?? ""),
        ),
      ).toBeInTheDocument();

      await user.click(screen.getByRole("button", { name: /Pick destination category/ }));
      await user.click(await screen.findByRole("option", { name: /Food & Dining/ }));
      expect(
        screen.getByText(
          (_, el) =>
            el?.tagName === "P" &&
            /8 transactions and 3 auto-tag rules will move into Food & Dining/.test(
              el.textContent ?? "",
            ),
        ),
      ).toBeInTheDocument();
      await user.click(screen.getByRole("button", { name: "Merge category" }));

      await waitFor(() => expect(mergeBody).not.toBeNull());
      expect(mergeBody).toEqual({
        target_category_id: 1,
        merge_children: true,
      });
      expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["categories"] });
      expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["dashboards"] });
      expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["transactions"] });
      expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["rules"] });
    });

    it("resets default nature to inherit when selecting a parent and labels income child inheritance", async () => {
      let sentBody: CategoryCreate | null = null;
      server.use(
        http.get("*/api/v1/categories", () => HttpResponse.json(richCategories)),
        http.post("*/api/v1/categories", async ({ request }) => {
          sentBody = (await request.json()) as CategoryCreate;
          return HttpResponse.json(
            buildCategory({
              id: 100,
              name: sentBody.name,
              kind: sentBody.kind ?? "spend",
              parent_id: sentBody.parent_id ?? null,
              nature: sentBody.nature ?? null,
              effective_nature: "fixed",
            }),
          );
        }),
      );

      const { user } = renderWithProviders(<CategoriesManager />);
      await user.click(await screen.findByRole("button", { name: "New category" }));

      // Switching from no-parent root default ("variable") to a Fixed parent resets to Inherit (null)
      await user.click(
        screen.getByRole("button", { name: /None \(Top-level parent category\)/ }),
      );
      await user.click(
        await screen.findByRole("menuitem", { name: "Housing & Utilities" }),
      );
      const inheritBtn = screen.getByRole("button", {
        name: /Inherit from parent \(Fixed\)/,
      });
      expect(inheritBtn).toHaveAttribute("aria-pressed", "true");

      await user.type(screen.getByPlaceholderText("e.g. Groceries"), "Water Tax");
      await user.click(screen.getByRole("button", { name: "Create" }));
      await waitFor(() => expect(sentBody).not.toBeNull());
      expect(sentBody).toMatchObject({
        name: "Water Tax",
        kind: "spend",
        parent_id: 2,
      });
      expect(sentBody).not.toHaveProperty("nature");

      // Opening for Income under an excluded parent displays parent-aware inherit label
      await user.click(screen.getByRole("button", { name: "New category" }));
      await user.click(
        within(screen.getByRole("dialog")).getByRole("button", { name: "Income" }),
      );
      await user.click(
        screen.getByRole("button", { name: /None \(Top-level parent category\)/ }),
      );
      await user.click(
        await screen.findByRole("menuitem", { name: "Redemptions & Maturities" }),
      );
      expect(
        screen.getByRole("button", { name: /Inherit from parent \(Excluded inflow\)/ }),
      ).toBeInTheDocument();
    });

    it("uses active child direct counts for MergeCategoryDialog preview and warns on Investments & Savings", async () => {
      const mergeParent = buildCategory({
        id: 20,
        name: "Old Dining",
        kind: "spend",
        // Simulates rolled-up total that also includes archived children's 5 txns & 3 rules
        txn_count: 10,
        direct_txn_count: 2,
        rule_count: 5,
        direct_rule_count: 1,
      });
      const mergeChild = buildCategory({
        id: 21,
        name: "Old Cafes",
        kind: "spend",
        parent_id: 20,
        color: null,
        txn_count: 3,
        direct_txn_count: 3,
        rule_count: 1,
        direct_rule_count: 1,
      });
      const dataset = [...richCategories, mergeParent, mergeChild];

      server.use(http.get("*/api/v1/categories", () => HttpResponse.json(dataset)));
      const { user } = renderWithProviders(<CategoriesManager />);

      await user.click(await screen.findByRole("button", { name: "Merge Old Dining" }));
      expect(
        screen.getByText(
          (_, el) =>
            el?.tagName === "P" &&
            /5 transactions and 2 auto-tag rules will move/.test(el.textContent ?? ""),
        ),
      ).toBeInTheDocument();
      await user.click(screen.getByRole("button", { name: "Cancel" }));

      await user.click(
        screen.getByRole("button", { name: "Merge Investments & Savings" }),
      );
      expect(
        screen.getByText(/future investment imports to recreate it/i),
      ).toBeInTheDocument();
    });

    it("keeps inherited icon preview on Edit-mode promotion and scopes merge warnings & merge_children=false", async () => {
      let patchBody: CategoryUpdate | null = null;
      let mergeBody: { target_category_id: number; merge_children?: boolean } | null = null;

      const rentSub = buildCategory({
        id: 22,
        name: "Rent & Society",
        kind: "spend",
        parent_id: 2,
        color: null,
        nature: null,
        effective_nature: "fixed",
        icon: null,
        display_icon: "home",
      });
      const mfSub = buildCategory({
        id: 23,
        name: "Mutual Funds & SIPs",
        kind: "spend",
        parent_id: 5,
        role: "investment_transfer",
        color: null,
        nature: null,
        effective_nature: "excluded",
        icon: null,
        display_icon: "trending-up",
      });
      const mergeParent = buildCategory({
        id: 20,
        name: "Old Dining",
        kind: "spend",
        txn_count: 5,
        direct_txn_count: 2,
        rule_count: 2,
        direct_rule_count: 1,
      });
      const mergeChild = buildCategory({
        id: 21,
        name: "Old Cafes",
        kind: "spend",
        parent_id: 20,
        color: null,
        txn_count: 3,
        direct_txn_count: 3,
        rule_count: 1,
        direct_rule_count: 1,
      });
      const dataset = [...richCategories, rentSub, mfSub, mergeParent, mergeChild];

      server.use(
        http.get("*/api/v1/categories", () => HttpResponse.json(dataset)),
        http.patch("*/api/v1/categories/22", async ({ request }) => {
          patchBody = (await request.json()) as CategoryUpdate;
          return HttpResponse.json({
            ...rentSub,
            parent_id: null,
            nature: "fixed",
            effective_nature: "fixed",
            icon: "home",
            display_icon: "home",
          });
        }),
        http.post("*/api/v1/categories/20/merge", async ({ request }) => {
          mergeBody = (await request.json()) as {
            target_category_id: number;
            merge_children?: boolean;
          };
          return HttpResponse.json({
            source_category_id: 20,
            target_category_id: mergeBody.target_category_id,
            archived_category_ids: [20],
            reparented_child_ids: [21],
            moved_transaction_count: 2,
            moved_pre_link_count: 0,
            merged_rule_count: 1,
          });
        }),
      );

      const { user } = renderWithProviders(<CategoriesManager />);

      // 1. Promoting Rent & Society preserves "home" preview icon and submits parent_id=null
      await user.click(await screen.findByRole("button", { name: "Edit Rent & Society" }));
      const dialog = screen.getByRole("dialog");
      await user.click(within(dialog).getByRole("button", { name: "Housing & Utilities" }));
      await user.click(
        await screen.findByRole("menuitem", { name: "None (Top-level parent category)" }),
      );
      expect(
        dialog.querySelector('h2')?.parentElement?.querySelector('svg path[d="M2.5 7.5 8 3l5.5 4.5"]'),
      ).not.toBeNull();
      await user.click(within(dialog).getByRole("button", { name: "Save" }));
      await waitFor(() => expect(patchBody).not.toBeNull());
      expect(patchBody).toEqual({ parent_id: null, nature: "fixed" });

      // 2. Mutual Funds & SIPs (subcategory) does not show root Investments & Savings warning
      await user.click(screen.getByRole("button", { name: "Merge Mutual Funds & SIPs" }));
      expect(screen.queryByText(/future investment imports to recreate it/i)).toBeNull();
      await user.click(screen.getByRole("button", { name: "Cancel" }));

      // 3. Unchecking merge children switches preview to direct counts and submits merge_children=false
      await user.click(screen.getByRole("button", { name: "Merge Old Dining" }));
      const mergeCheckbox = screen.getByRole("checkbox");
      await user.click(mergeCheckbox);
      expect(
        screen.getByText(
          (_, el) =>
            el?.tagName === "P" &&
            /2 transactions and 1 auto-tag rule will move/.test(el.textContent ?? ""),
        ),
      ).toBeInTheDocument();
      await user.click(screen.getByRole("button", { name: /Pick destination category/ }));
      await user.click(await screen.findByRole("option", { name: /Food & Dining/ }));
      await user.click(screen.getByRole("button", { name: "Merge category" }));
      await waitFor(() => expect(mergeBody).not.toBeNull());
      expect(mergeBody).toEqual({ target_category_id: 1, merge_children: false });
    });

    it("does not send icon: null when clearing a subcategory icon to Inherit before promoting to root", async () => {
      let patchBody: CategoryUpdate | null = null;
      const customSub = buildCategory({
        id: 24,
        name: "Takeout",
        kind: "spend",
        parent_id: 1,
        color: null,
        nature: null,
        effective_nature: "variable",
        icon: "utensils",
        display_icon: "utensils",
      });
      server.use(
        http.get("*/api/v1/categories", () =>
          HttpResponse.json([...richCategories, customSub]),
        ),
        http.patch("*/api/v1/categories/24", async ({ request }) => {
          patchBody = (await request.json()) as CategoryUpdate;
          return HttpResponse.json({
            ...customSub,
            parent_id: null,
            nature: "variable",
            effective_nature: "variable",
          });
        }),
      );

      const { user } = renderWithProviders(<CategoriesManager />);

      await user.click(await screen.findByRole("button", { name: "Edit Takeout" }));
      const dialog = screen.getByRole("dialog");
      await user.click(within(dialog).getByRole("button", { name: "Inherit parent icon" }));
      await user.click(within(dialog).getByRole("button", { name: "Food & Dining" }));
      await user.click(
        await screen.findByRole("menuitem", { name: "None (Top-level parent category)" }),
      );
      await user.click(within(dialog).getByRole("button", { name: "Save" }));
      await waitFor(() => expect(patchBody).not.toBeNull());
      expect(patchBody).toEqual({ parent_id: null, nature: "variable" });
    });
  });
});
