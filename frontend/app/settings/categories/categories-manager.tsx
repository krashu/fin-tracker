"use client";

/**
 * Category operational hub + CRUD (PRD §F5). Reads/writes the shared ["categories"]
 * query with server-rolled stats (`?include_stats=true`), so creates, edits, merges,
 * and archives invalidate dashboards, rules, and transactions cleanly (PRD §F9).
 */
import Link from "next/link";
import { useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { Sensitive } from "@/components/balance-visibility";
import { CategoryBadge } from "@/components/categories/category-badge";
import { CategorySelector } from "@/components/categories/category-selector";
import { Field, TextInput } from "@/components/form/fields";
import { IconArchive, IconChevronDown, IconPlus } from "@/components/icons";
import {
  CATEGORY_ICON_LABELS,
  CATEGORY_ICON_SLUGS,
  CategoryIcon,
  DEFAULT_CATEGORY_ICON,
} from "@/components/icons/category-icons";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import {
  ApiError,
  createCategory,
  deleteCategory,
  getCategoryPalette,
  listCategories,
  mergeCategory,
  patchCategory,
  type CategoryColor,
  type CategoryCreate,
  type CategoryKind,
  type CategoryNature,
  type CategoryRead,
  type CategoryUpdate,
} from "@/lib/api/client";
import {
  CATEGORY_KIND_LABELS,
  buildCategoryTree,
  getReparentingOptions,
  type CategoryTreeNode,
} from "@/lib/categories";
import { compactINR } from "@/lib/format";
import { invalidateRules } from "@/lib/queries/invalidate";
import { cn } from "@/lib/utils";

const KINDS: readonly CategoryKind[] = ["spend", "income"];
type KindFilter = "all" | CategoryKind;
type NatureFilter = "all" | CategoryNature;

const NATURE_PILL_LABELS: Record<CategoryNature, string> = {
  fixed: "Fixed",
  variable: "Variable",
  excluded: "Excluded",
};

const NATURE_FILTER_OPTIONS: readonly { value: NatureFilter; label: string }[] = [
  { value: "all", label: "All" },
  { value: "fixed", label: "Fixed" },
  { value: "variable", label: "Variable" },
  { value: "excluded", label: "Excluded" },
];

type CategoryDialog =
  | null
  | {
      kind: "create";
      defaultParentId?: number | null;
      defaultKind?: CategoryKind;
    }
  | { kind: "edit"; category: CategoryRead }
  | {
      kind: "merge";
      category: CategoryRead;
      subcategories: CategoryRead[];
    }
  | {
      kind: "archive";
      category: CategoryRead;
      subcategories: CategoryRead[];
    };

export function CategoriesManager() {
  const categoriesQuery = useQuery({
    queryKey: ["categories", { includeStats: true }],
    queryFn: () => listCategories({ includeStats: true }),
  });
  const categories = useMemo(
    () => categoriesQuery.data ?? [],
    [categoriesQuery.data],
  );

  const [kindFilter, setKindFilter] = useState<KindFilter>("all");
  const [natureFilter, setNatureFilter] = useState<NatureFilter>("all");
  const [dialog, setDialog] = useState<CategoryDialog>(null);
  const closeDialog = () => setDialog(null);

  const rootCategoriesCount = useMemo(
    () => categories.filter((c) => c.parent_id === null).length,
    [categories],
  );

  const visibleKinds = useMemo(
    () => (kindFilter === "all" ? KINDS : KINDS.filter((k) => k === kindFilter)),
    [kindFilter],
  );

  const hasAnyVisible = useMemo(() => {
    if (categories.length === 0) return false;
    return visibleKinds.some((k) => {
      const ofKind = categories.filter((c) => c.kind === k);
      if (natureFilter === "all") return ofKind.length > 0;
      return ofKind.some((c) => c.effective_nature === natureFilter);
    });
  }, [categories, visibleKinds, natureFilter]);

  return (
    <Card className="max-w-3xl">
      <CardHeader className="flex flex-row items-center justify-between border-b">
        <div>
          <CardTitle className="text-[14px]">
            {categories.length}{" "}
            {categories.length === 1 ? "category" : "categories"}
          </CardTitle>
          <p className="mt-0.5 text-[12px] text-muted-foreground">
            {rootCategoriesCount} parent{" "}
            {rootCategoriesCount === 1 ? "category" : "categories"} ·{" "}
            {categories.length - rootCategoriesCount} subcategories
          </p>
        </div>
        <Button
          type="button"
          onClick={() =>
            setDialog({
              kind: "create",
              defaultKind: kindFilter === "income" ? "income" : "spend",
            })
          }
          className="h-8 gap-1.5 px-2.5 text-[12px] font-medium"
        >
          <IconPlus className="size-3" />
          New category
        </Button>
      </CardHeader>

      {categories.length > 0 ? (
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border/60 bg-muted/20 px-4 py-2">
          {/* Kind Toggle */}
          <div
            role="group"
            aria-label="Category type"
            className="inline-flex rounded-md border border-border bg-background p-0.5"
          >
            {(
              [
                { value: "all", label: "All types" },
                { value: "spend", label: "Spend" },
                { value: "income", label: "Income" },
              ] as const
            ).map((opt) => (
              <button
                key={opt.value}
                type="button"
                aria-pressed={kindFilter === opt.value}
                onClick={() => setKindFilter(opt.value)}
                className={cn(
                  "rounded-[5px] px-2.5 py-1 text-[11.5px] font-medium transition-colors",
                  kindFilter === opt.value
                    ? "bg-primary text-primary-foreground"
                    : "text-muted-foreground hover:text-foreground",
                )}
              >
                {opt.label}
              </button>
            ))}
          </div>

          {/* Classification Nature Pills */}
          <div
            role="group"
            aria-label="Filter by nature"
            className="flex flex-wrap items-center gap-1"
          >
            {NATURE_FILTER_OPTIONS.map((opt) => (
              <button
                key={opt.value}
                type="button"
                aria-pressed={natureFilter === opt.value}
                onClick={() => setNatureFilter(opt.value)}
                className={cn(
                  "rounded-full border px-2.5 py-0.5 text-[11px] font-medium transition-colors",
                  natureFilter === opt.value
                    ? "border-primary/40 bg-primary/10 text-primary"
                    : "border-border/80 bg-background text-muted-foreground hover:text-foreground",
                )}
              >
                {opt.label}
              </button>
            ))}
          </div>
        </div>
      ) : null}

      <CardContent className="px-0">
        {categoriesQuery.isPending ? (
          <Row tone="muted">Loading…</Row>
        ) : categoriesQuery.isError ? (
          <Row tone="error">Couldn’t load categories — is the API running?</Row>
        ) : categories.length === 0 ? (
          <Row tone="muted">No categories yet — add one with New category.</Row>
        ) : !hasAnyVisible ? (
          <Row tone="muted">
            No categories match this filter.
          </Row>
        ) : (
          visibleKinds.map((kind) => (
            <CategorySection
              key={kind}
              kind={kind}
              allCategories={categories}
              natureFilter={natureFilter}
              onAddSubcategory={(parent) =>
                setDialog({
                  kind: "create",
                  defaultParentId: parent.id,
                  defaultKind: parent.kind,
                })
              }
              onEdit={(c) => setDialog({ kind: "edit", category: c })}
              onMerge={(c, subcategories) =>
                setDialog({ kind: "merge", category: c, subcategories })
              }
              onArchive={(c, subcategories) =>
                setDialog({ kind: "archive", category: c, subcategories })
              }
            />
          ))
        )}
      </CardContent>

      {dialog?.kind === "create" ? (
        <CategoryFormDialog
          mode="create"
          allCategories={categories}
          defaultParentId={dialog.defaultParentId ?? null}
          defaultKind={dialog.defaultKind ?? "spend"}
          onClose={closeDialog}
        />
      ) : dialog?.kind === "edit" ? (
        <CategoryFormDialog
          key={dialog.category.id}
          mode="edit"
          category={dialog.category}
          allCategories={categories}
          onClose={closeDialog}
        />
      ) : dialog?.kind === "merge" ? (
        <MergeCategoryDialog
          key={`merge-${dialog.category.id}`}
          category={dialog.category}
          subcategories={dialog.subcategories}
          allCategories={categories}
          onClose={closeDialog}
        />
      ) : dialog?.kind === "archive" ? (
        <ArchiveConfirm
          category={dialog.category}
          subcategories={dialog.subcategories}
          allCategories={categories}
          onClose={closeDialog}
        />
      ) : null}
    </Card>
  );
}

function Row({
  children,
  tone,
}: {
  children: React.ReactNode;
  tone: "muted" | "error";
}) {
  return (
    <p
      className={cn(
        "px-4 py-8 text-center text-[13px]",
        tone === "error" ? "text-neg" : "text-muted-foreground",
      )}
    >
      {children}
    </p>
  );
}

/** Quiet exception-only nature pill (`Fixed` / `Excluded`); returns null for default `variable`/earned. */
function ExceptionNaturePill({ nature }: { nature: CategoryNature | null }) {
  if (nature !== "fixed" && nature !== "excluded") return null;
  return (
    <span
      className={cn(
        "shrink-0 rounded px-1.5 py-0.5 text-[10px] font-medium",
        nature === "fixed"
          ? "bg-muted text-muted-foreground"
          : "border border-border/80 bg-muted/40 text-muted-foreground",
      )}
      title={
        nature === "fixed"
          ? "Fixed commitment — smoothed over 12 months in spend baselines"
          : "Excluded from living spend and earned income aggregates"
      }
    >
      {NATURE_PILL_LABELS[nature]}
    </span>
  );
}

function CategoryStatsMeta({ category }: { category: CategoryRead }) {
  const txnCount = category.txn_count;
  const avgPaise = category.trailing_12m_avg_paise;
  if (txnCount == null && avgPaise == null) return null;

  const href =
    category.kind === "income"
      ? `/expenses?type=income&category=${category.id}`
      : `/expenses?category=${category.id}`;

  return (
    <div className="hidden sm:flex items-center gap-2 text-[11px] text-muted-foreground">
      {avgPaise != null && avgPaise !== 0 ? (
        <span
          className="tabular-nums text-muted-foreground/85"
          title="Trailing 12-month monthly average"
        >
          <Sensitive>{compactINR(avgPaise)}/mo</Sensitive>
        </span>
      ) : null}
      {txnCount != null ? (
        txnCount > 0 ? (
          <Link
            href={href}
            className="tabular-nums font-medium text-primary/90 hover:text-primary hover:underline"
            title={`View ${txnCount} transactions in ${category.name}`}
          >
            {txnCount} {txnCount === 1 ? "txn" : "txns"} →
          </Link>
        ) : (
          <span className="tabular-nums text-muted-foreground/60">0 txns</span>
        )
      ) : null}
    </div>
  );
}

function CategorySection({
  kind,
  allCategories,
  natureFilter,
  onAddSubcategory,
  onEdit,
  onMerge,
  onArchive,
}: {
  kind: CategoryKind;
  allCategories: CategoryRead[];
  natureFilter: NatureFilter;
  onAddSubcategory: (parent: CategoryRead) => void;
  onEdit: (c: CategoryRead) => void;
  onMerge: (c: CategoryRead, subcategories: CategoryRead[]) => void;
  onArchive: (c: CategoryRead, subcategories: CategoryRead[]) => void;
}) {
  const kindCategories = useMemo(
    () => allCategories.filter((c) => c.kind === kind),
    [allCategories, kind],
  );

  const tree = useMemo(() => {
    const built = buildCategoryTree(kindCategories);
    if (natureFilter === "all") return built;
    return built
      .map((parent) => {
        const parentMatches = parent.effective_nature === natureFilter;
        const matchingSubs = parent.subcategories.filter(
          (s) => s.effective_nature === natureFilter,
        );
        if (!parentMatches && matchingSubs.length === 0) return null;
        return {
          ...parent,
          subcategories: matchingSubs,
        };
      })
      .filter((node): node is CategoryTreeNode => node !== null);
  }, [kindCategories, natureFilter]);

  if (tree.length === 0) return null;

  return (
    <>
      <p className="border-b border-border/60 bg-muted/30 px-4 py-1.5 text-xs font-medium uppercase tracking-wide text-foreground/70">
        {CATEGORY_KIND_LABELS[kind]}
      </p>
      {tree.map((parent) => {
        const allSubs = kindCategories.filter((c) => c.parent_id === parent.id);
        return (
          <ParentCategoryCard
            key={parent.id}
            parent={parent}
            onAddSubcategory={() => onAddSubcategory(parent)}
            onEditParent={() => onEdit(parent)}
            onMergeParent={() => onMerge(parent, allSubs)}
            onArchiveParent={() => onArchive(parent, allSubs)}
            onEditSubcategory={(sub) => onEdit(sub)}
            onMergeSubcategory={(sub) => onMerge(sub, [])}
            onArchiveSubcategory={(sub) => onArchive(sub, [])}
          />
        );
      })}
    </>
  );
}

function ParentCategoryCard({
  parent,
  onAddSubcategory,
  onEditParent,
  onMergeParent,
  onArchiveParent,
  onEditSubcategory,
  onMergeSubcategory,
  onArchiveSubcategory,
}: {
  parent: CategoryTreeNode;
  onAddSubcategory: () => void;
  onEditParent: () => void;
  onMergeParent: () => void;
  onArchiveParent: () => void;
  onEditSubcategory: (sub: CategoryRead) => void;
  onMergeSubcategory: (sub: CategoryRead) => void;
  onArchiveSubcategory: (sub: CategoryRead) => void;
}) {
  const canMergeParent =
    parent.role !== "fallback" && parent.role !== "cashback";
  const canArchiveParent = parent.role !== "fallback";

  return (
    <div className="border-b border-border/60 last:border-b-0">
      {/* Root Category Row */}
      <div className="flex items-center gap-3 bg-card px-4 py-2.5 transition-colors hover:bg-muted/30">
        <CategoryBadge
          categoryId={parent.id}
          color={parent.display_color}
          icon={parent.display_icon}
        />
        <div className="flex min-w-0 flex-1 items-center gap-2">
          <span className="truncate text-[13px] font-semibold text-foreground">
            {parent.name}
          </span>
          <ExceptionNaturePill nature={parent.effective_nature} />
          {parent.subcategories.length > 0 ? (
            <span className="shrink-0 text-[11px] text-muted-foreground/70">
              ({parent.subcategories.length}{" "}
              {parent.subcategories.length === 1
                ? "subcategory"
                : "subcategories"}
              )
            </span>
          ) : null}
        </div>

        <CategoryStatsMeta category={parent} />

        <div className="flex items-center gap-0.5">
          <Button
            type="button"
            variant="ghost"
            onClick={onAddSubcategory}
            aria-label={`Add subcategory to ${parent.name}`}
            title="Add subcategory"
            className="h-7 gap-1 px-2 text-[12px] text-muted-foreground hover:text-foreground"
          >
            <IconPlus className="size-3" />
            <span className="hidden md:inline">Subcategory</span>
          </Button>
          {canMergeParent ? (
            <Button
              type="button"
              variant="ghost"
              onClick={onMergeParent}
              aria-label={`Merge ${parent.name}`}
              title="Merge into..."
              className="h-7 px-2 text-[12px] text-muted-foreground hover:text-foreground"
            >
              Merge
            </Button>
          ) : null}
          <Button
            type="button"
            variant="ghost"
            onClick={onEditParent}
            aria-label={`Edit ${parent.name}`}
            className="h-7 px-2 text-[12px]"
          >
            Edit
          </Button>
          {canArchiveParent ? (
            <Button
              type="button"
              variant="ghost"
              onClick={onArchiveParent}
              className="h-7 px-2 text-[12px] text-muted-foreground hover:text-neg"
              aria-label={`Archive ${parent.name}`}
              title="Archive"
            >
              <IconArchive className="size-3.5" />
            </Button>
          ) : null}
        </div>
      </div>

      {/* Subcategories */}
      {parent.subcategories.length > 0 ? (
        <div className="bg-muted/15 pb-1">
          {parent.subcategories.map((sub) => {
            const subIsNatureException =
              sub.effective_nature !== parent.effective_nature &&
              (sub.effective_nature === "fixed" ||
                sub.effective_nature === "excluded");
            const canMergeSub = sub.role !== "cashback";
            return (
              <div
                key={sub.id}
                className="ml-6 flex items-center gap-2.5 border-l-2 border-border/60 py-1.5 pl-4 pr-4 transition-colors hover:bg-muted/40"
              >
                <CategoryBadge
                  categoryId={sub.id}
                  color={sub.display_color}
                  icon={sub.display_icon}
                  className="size-5"
                />
                <div className="flex min-w-0 flex-1 items-center gap-2">
                  <span className="truncate text-[12.5px] font-normal text-foreground/90">
                    {sub.name}
                  </span>
                  {subIsNatureException ? (
                    <ExceptionNaturePill nature={sub.effective_nature} />
                  ) : null}
                </div>

                <CategoryStatsMeta category={sub} />

                <div className="flex items-center gap-0.5">
                  {canMergeSub ? (
                    <Button
                      type="button"
                      variant="ghost"
                      onClick={() => onMergeSubcategory(sub)}
                      aria-label={`Merge ${sub.name}`}
                      title="Merge into..."
                      className="h-6 px-1.5 text-[11.5px] text-muted-foreground hover:text-foreground"
                    >
                      Merge
                    </Button>
                  ) : null}
                  <Button
                    type="button"
                    variant="ghost"
                    onClick={() => onEditSubcategory(sub)}
                    aria-label={`Edit ${sub.name}`}
                    className="h-6 px-2 text-[11.5px]"
                  >
                    Edit
                  </Button>
                  <Button
                    type="button"
                    variant="ghost"
                    onClick={() => onArchiveSubcategory(sub)}
                    className="h-6 px-1.5 text-[11.5px] text-muted-foreground hover:text-neg"
                    aria-label={`Archive ${sub.name}`}
                    title="Archive"
                  >
                    <IconArchive className="size-3" />
                  </Button>
                </div>
              </div>
            );
          })}
        </div>
      ) : null}
    </div>
  );
}

type CategoryFormDialogProps =
  | {
      mode: "create";
      allCategories: CategoryRead[];
      defaultParentId?: number | null;
      defaultKind?: CategoryKind;
      onClose: () => void;
    }
  | {
      mode: "edit";
      category: CategoryRead;
      allCategories: CategoryRead[];
      onClose: () => void;
    };

function CategoryFormDialog(props: CategoryFormDialogProps) {
  const { onClose, allCategories } = props;
  const category = props.mode === "edit" ? props.category : undefined;
  const queryClient = useQueryClient();

  const [name, setName] = useState(category?.name ?? "");
  const [kind, setKind] = useState<CategoryKind>(
    category?.kind ??
      (props.mode === "create" ? (props.defaultKind ?? "spend") : "spend"),
  );
  const [parentId, setParentId] = useState<number | null>(() => {
    if (props.mode === "create") {
      return props.defaultParentId ?? null;
    }
    return props.category.parent_id ?? null;
  });

  const [pickedColor, setPickedColor] = useState<CategoryColor | null>(
    props.mode === "edit" ? (props.category.color ?? null) : null,
  );
  const [pickedNature, setPickedNature] = useState<CategoryNature | null>(() => {
    if (props.mode === "edit") {
      return props.category.nature;
    }
    if ((props.defaultKind ?? "spend") === "spend" && props.defaultParentId == null) {
      return "variable";
    }
    return null;
  });
  const [pickedIcon, setPickedIcon] = useState<string | null>(
    props.mode === "edit" ? props.category.icon : null,
  );

  const paletteQuery = useQuery({
    queryKey: ["category-palette"],
    queryFn: getCategoryPalette,
    staleTime: Infinity,
  });

  const eligibleParents = useMemo(() => {
    return getReparentingOptions(category ?? null, allCategories, kind);
  }, [category, allCategories, kind]);

  const selectedParent = useMemo(
    () => allCategories.find((c) => c.id === parentId) ?? null,
    [allCategories, parentId],
  );

  const isParentWithChildren = useMemo(() => {
    if (!category) return false;
    return allCategories.some((c) => c.parent_id === category.id);
  }, [category, allCategories]);

  function handleKindChange(nextKind: CategoryKind) {
    setKind(nextKind);
    const nextParent =
      selectedParent && selectedParent.kind === nextKind ? selectedParent : null;
    if (selectedParent && selectedParent.kind !== nextKind) {
      setParentId(null);
    }
    if (nextKind === "income") {
      setPickedNature((prev) => (prev === "excluded" ? "excluded" : null));
    } else if (nextParent == null) {
      setPickedNature((prev) => prev ?? "variable");
    } else {
      setPickedNature(null);
    }
  }

  function handleParentChange(nextParentId: number | null) {
    const prevParentId = parentId;
    setParentId(nextParentId);
    if (nextParentId != null) {
      if (prevParentId !== nextParentId) {
        setPickedNature(null);
      }
    } else if (kind === "spend") {
      setPickedNature(
        pickedNature ?? selectedParent?.effective_nature ?? "variable",
      );
    }
  }

  const isFallback = category?.role === "fallback";
  const isCashback = category?.role === "cashback";

  const mutation = useMutation({
    mutationFn: () => {
      const trimmedName = name.trim();
      if (props.mode === "create") {
        const payload: CategoryCreate = {
          name: trimmedName,
          kind,
          parent_id: parentId,
          ...(pickedColor != null ? { color: pickedColor } : {}),
          ...(pickedIcon != null ? { icon: pickedIcon } : {}),
        };
        if (kind === "spend") {
          if (parentId == null) {
            payload.nature = pickedNature ?? "variable";
          } else if (pickedNature != null) {
            payload.nature = pickedNature;
          }
        } else if (pickedNature === "excluded") {
          payload.nature = "excluded";
        }
        return createCategory(payload);
      }
      const body: CategoryUpdate = {};
      if (trimmedName !== props.category.name) body.name = trimmedName;
      if (
        pickedColor !== (props.category.color ?? null) &&
        !(pickedColor === null && parentId == null)
      ) {
        body.color = pickedColor;
      }
      if (parentId !== (props.category.parent_id ?? null)) {
        body.parent_id = parentId;
      }
      if (pickedNature !== (props.category.nature ?? null)) {
        if (!(kind === "spend" && parentId == null && pickedNature === null)) {
          body.nature = pickedNature;
        }
      }
      if (
        pickedIcon !== (props.category.icon ?? null) &&
        !(pickedIcon === null && parentId == null)
      ) {
        body.icon = pickedIcon;
      }
      return patchCategory(props.category.id, body);
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["categories"] });
      queryClient.invalidateQueries({ queryKey: ["dashboards"] });
      invalidateRules(queryClient);
      onClose();
    },
  });

  const color = pickedColor;
  const trimmed = name.trim();
  const colorChanged =
    props.mode === "edit" && color !== (props.category.color ?? null);
  const parentChanged =
    props.mode === "edit" && parentId !== (props.category.parent_id ?? null);
  const natureChanged =
    props.mode === "edit" && pickedNature !== (props.category.nature ?? null);
  const iconChanged =
    props.mode === "edit" && pickedIcon !== (props.category.icon ?? null);
  const changed =
    props.mode === "create"
      ? trimmed.length > 0
      : trimmed !== props.category.name ||
        colorChanged ||
        parentChanged ||
        natureChanged ||
        iconChanged;
  const canSubmit = trimmed.length > 0 && changed && !mutation.isPending;

  const previewColor =
    pickedColor ??
    selectedParent?.display_color ??
    category?.display_color ??
    paletteQuery.data?.colors?.[0] ??
    "#2a78d6";
  const previewIcon =
    pickedIcon ??
    selectedParent?.display_icon ??
    (props.mode === "edit" ? category?.display_icon : DEFAULT_CATEGORY_ICON) ??
    DEFAULT_CATEGORY_ICON;

  return (
    <Dialog open onOpenChange={(open) => (open ? null : onClose())}>
      <DialogContent className="max-h-[90vh] max-w-md overflow-y-auto">
        <DialogHeader>
          <div className="flex items-center gap-2.5">
            <CategoryBadge
              categoryId={category?.id ?? null}
              color={previewColor}
              icon={previewIcon}
            />
            <DialogTitle>
              {props.mode === "create"
                ? parentId != null
                  ? "New subcategory"
                  : "New category"
                : "Edit category"}
            </DialogTitle>
          </div>
          <DialogDescription className="sr-only">
            {props.mode === "create"
              ? "Add a category for tagging transactions."
              : "Edit this category's name, parent, nature, icon, and color."}
          </DialogDescription>
        </DialogHeader>

        {props.mode === "edit" && category?.is_seeded ? (
          <p className="rounded-md bg-muted/50 px-2.5 py-1.5 text-[11px] text-muted-foreground">
            Default category ·{" "}
            {isFallback
              ? "required fallback bucket for imports."
              : "you can rename, reclassify, merge, or archive it anytime."}
          </p>
        ) : null}

        <Field label="Name">
          <TextInput
            value={name}
            onChange={setName}
            placeholder={
              parentId != null ? "e.g. Groceries" : "e.g. Food & Dining"
            }
            autoFocus
            maxLength={64}
            disabled={isFallback}
          />
          {isFallback ? (
            <p className="mt-1.5 text-[11px] text-muted-foreground">
              The fallback category can’t be renamed: imports find it by name.
            </p>
          ) : null}
        </Field>

        <div className="mt-3">
          <Field label="Type">
            {props.mode === "create" ? (
              <div className="grid grid-cols-2 gap-1 rounded-md border border-border bg-background p-0.5">
                {KINDS.map((k) => (
                  <button
                    key={k}
                    type="button"
                    onClick={() => handleKindChange(k)}
                    className={cn(
                      "rounded-[5px] py-1.5 text-[12px] font-medium transition-colors",
                      kind === k
                        ? "bg-primary text-primary-foreground"
                        : "text-muted-foreground hover:text-foreground",
                    )}
                  >
                    {CATEGORY_KIND_LABELS[k]}
                  </button>
                ))}
              </div>
            ) : (
              <span className="text-[12.5px] text-muted-foreground">
                {CATEGORY_KIND_LABELS[kind]}
                <span className="ml-1.5 text-[11px]">· can’t be changed</span>
              </span>
            )}
          </Field>
        </div>

        {/* Parent Category Selector / Reparenting */}
        <div className="mt-3">
          <Field label="Parent category (optional)">
            {isFallback ? (
              <div className="rounded-md border border-border/80 bg-muted/40 px-3 py-2 text-[12px] text-muted-foreground">
                The fallback category is always top-level.
              </div>
            ) : isParentWithChildren ? (
              <div className="rounded-md border border-border/80 bg-muted/40 px-3 py-2 text-[12px] text-muted-foreground">
                Parent category with active subcategories — cannot be nested
                under another category.
              </div>
            ) : (
              <DropdownMenu>
                <DropdownMenuTrigger asChild>
                  <Button
                    type="button"
                    variant="outline"
                    className="h-9 w-full justify-between px-2.5 text-[12.5px] font-normal"
                  >
                    <span className={cn(!selectedParent && "text-muted-foreground")}>
                      {selectedParent
                        ? selectedParent.name
                        : "None (Top-level parent category)"}
                    </span>
                    <IconChevronDown className="size-3 text-muted-foreground" />
                  </Button>
                </DropdownMenuTrigger>
                <DropdownMenuContent
                  align="start"
                  className="max-h-60 w-[--radix-dropdown-menu-trigger-width]"
                >
                  <DropdownMenuItem onSelect={() => handleParentChange(null)}>
                    <span className="text-muted-foreground">
                      None (Top-level parent category)
                    </span>
                  </DropdownMenuItem>
                  {eligibleParents.map((p) => (
                    <DropdownMenuItem
                      key={p.id}
                      onSelect={() => handleParentChange(p.id)}
                    >
                      {p.name}
                    </DropdownMenuItem>
                  ))}
                </DropdownMenuContent>
              </DropdownMenu>
            )}
          </Field>
        </div>

        {/* Classification Nature */}
        <div className="mt-3">
          <Field label="Classification">
            {kind === "spend" ? (
              <div className="space-y-1.5">
                {parentId != null ? (
                  <button
                    type="button"
                    disabled={isFallback}
                    aria-pressed={pickedNature === null}
                    onClick={() => setPickedNature(null)}
                    className={cn(
                      "w-full rounded-md border px-2.5 py-1.5 text-left text-[12px] transition-colors",
                      pickedNature === null
                        ? "border-primary bg-primary/8 font-medium text-foreground"
                        : "border-border text-muted-foreground hover:text-foreground",
                    )}
                  >
                    Inherit from parent (
                    {NATURE_PILL_LABELS[
                      selectedParent?.effective_nature ?? "variable"
                    ]}
                    )
                  </button>
                ) : null}
                <div className="grid grid-cols-3 gap-1">
                  {(
                    [
                      {
                        value: "fixed" as const,
                        label: "Fixed",
                        desc: "Bills & EMIs (12m avg)",
                      },
                      {
                        value: "variable" as const,
                        label: "Variable",
                        desc: "Everyday spend (3m avg)",
                      },
                      {
                        value: "excluded" as const,
                        label: "Excluded",
                        desc: "Out of living spend",
                      },
                    ] as const
                  ).map((opt) => {
                    const disabled =
                      isFallback || (isCashback && opt.value === "excluded");
                    return (
                      <button
                        key={opt.value}
                        type="button"
                        disabled={disabled}
                        aria-pressed={pickedNature === opt.value}
                        onClick={() => setPickedNature(opt.value)}
                        title={opt.desc}
                        className={cn(
                          "rounded-md border px-2 py-1.5 text-left transition-colors disabled:opacity-45",
                          pickedNature === opt.value
                            ? "border-primary bg-primary/8 text-foreground"
                            : "border-border text-muted-foreground hover:text-foreground",
                        )}
                      >
                        <span className="block text-[11.5px] font-medium">
                          {opt.label}
                        </span>
                        <span className="block text-[10px] text-muted-foreground">
                          {opt.desc}
                        </span>
                      </button>
                    );
                  })}
                </div>
              </div>
            ) : (
              <div className="grid grid-cols-2 gap-1">
                <button
                  type="button"
                  disabled={isFallback}
                  aria-pressed={pickedNature === null}
                  onClick={() => setPickedNature(null)}
                  className={cn(
                    "rounded-md border px-2.5 py-1.5 text-left transition-colors disabled:opacity-45",
                    pickedNature === null
                      ? "border-primary bg-primary/8 text-foreground"
                      : "border-border text-muted-foreground hover:text-foreground",
                  )}
                >
                  <span className="block text-[11.5px] font-medium">
                    {parentId != null
                      ? `Inherit from parent (${
                          selectedParent?.effective_nature === "excluded"
                            ? "Excluded inflow"
                            : "Earned income"
                        })`
                      : "Earned income"}
                  </span>
                  <span className="block text-[10px] text-muted-foreground">
                    {parentId != null &&
                    selectedParent?.effective_nature === "excluded"
                      ? "Inherits redemptions & capital returns"
                      : "Counted in cashflow & savings"}
                  </span>
                </button>
                <button
                  type="button"
                  disabled={isFallback}
                  aria-pressed={pickedNature === "excluded"}
                  onClick={() => setPickedNature("excluded")}
                  className={cn(
                    "rounded-md border px-2.5 py-1.5 text-left transition-colors disabled:opacity-45",
                    pickedNature === "excluded"
                      ? "border-primary bg-primary/8 text-foreground"
                      : "border-border text-muted-foreground hover:text-foreground",
                  )}
                >
                  <span className="block text-[11.5px] font-medium">
                    Excluded inflow
                  </span>
                  <span className="block text-[10px] text-muted-foreground">
                    Redemptions &amp; capital returns
                  </span>
                </button>
              </div>
            )}
          </Field>
        </div>

        {/* Icon Picker */}
        <div className="mt-3">
          <Field
            label={
              parentId != null
                ? "Icon (optional, inherits parent by default)"
                : "Icon"
            }
          >
            <div className="flex flex-wrap gap-1">
              {parentId != null ? (
                <button
                  type="button"
                  onClick={() => setPickedIcon(null)}
                  aria-label="Inherit parent icon"
                  aria-pressed={pickedIcon === null}
                  title="Inherit parent icon"
                  className={cn(
                    "flex h-7 items-center justify-center rounded-md border border-dashed border-border px-2 text-[11px] text-muted-foreground transition-colors hover:bg-muted",
                    pickedIcon === null &&
                      "border-primary bg-primary/8 font-medium text-primary",
                  )}
                >
                  Inherit
                </button>
              ) : null}
              {CATEGORY_ICON_SLUGS.map((slug) => (
                <button
                  key={slug}
                  type="button"
                  onClick={() => setPickedIcon(slug)}
                  aria-label={`Icon ${slug}`}
                  aria-pressed={pickedIcon === slug}
                  title={CATEGORY_ICON_LABELS[slug]}
                  className={cn(
                    "flex size-7 items-center justify-center rounded-md border border-border/80 text-muted-foreground transition-colors hover:bg-muted hover:text-foreground",
                    pickedIcon === slug &&
                      "border-primary bg-primary/10 text-primary",
                  )}
                >
                  <CategoryIcon icon={slug} className="size-3.5" />
                </button>
              ))}
            </div>
          </Field>
        </div>

        {/* Color Palette */}
        <div className="mt-3">
          <Field
            label={
              parentId != null
                ? "Color (optional, inherits parent by default)"
                : "Color"
            }
          >
            <div className="flex flex-wrap gap-1.5">
              {parentId != null ? (
                <button
                  type="button"
                  onClick={() => setPickedColor(null)}
                  aria-label="No custom color"
                  aria-pressed={color === null}
                  title="Inherit parent category color"
                  className={cn(
                    "size-6 rounded-md border border-dashed border-border transition-colors hover:bg-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 focus-visible:ring-offset-card",
                    color === null &&
                      "ring-2 ring-ring/30 ring-offset-2 ring-offset-card dark:ring-ring/40",
                  )}
                />
              ) : null}
              {paletteQuery.isPending ? (
                <p className="text-[11.5px] text-muted-foreground">Loading colors…</p>
              ) : null}
              {paletteQuery.isError ? (
                <p className="text-[11.5px] text-neg">Couldn’t load the color palette.</p>
              ) : null}
              {(paletteQuery.data?.colors ?? []).map((c) => (
                <button
                  key={c}
                  type="button"
                  onClick={() => setPickedColor(c)}
                  aria-label={`Color ${c}`}
                  aria-pressed={color === c}
                  className={cn(
                    "size-6 rounded-md border border-border transition-transform focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 focus-visible:ring-offset-card",
                    color === c &&
                      "ring-2 ring-ring/30 ring-offset-2 ring-offset-card dark:ring-ring/40",
                  )}
                  style={{ backgroundColor: c }}
                />
              ))}
            </div>
            {props.mode === "create" && parentId == null && color === null ? (
              <p className="mt-1 text-[11.5px] text-muted-foreground">
                A palette color is assigned when you save.
              </p>
            ) : null}
          </Field>
        </div>

        {mutation.isError ? (
          <p className="mt-2 text-[12px] text-neg">
            {mutation.error instanceof ApiError
              ? mutation.error.detail
              : "Couldn’t save — try again."}
          </p>
        ) : null}

        <DialogFooter className="mt-4">
          <Button
            variant="ghost"
            className="h-8 px-3 text-[12.5px]"
            onClick={onClose}
            disabled={mutation.isPending}
          >
            Cancel
          </Button>
          <Button
            className="h-8 px-3 text-[12.5px]"
            onClick={() => mutation.mutate()}
            disabled={!canSubmit}
          >
            {mutation.isPending
              ? "Saving…"
              : props.mode === "create"
                ? "Create"
                : "Save"}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

function MergeCategoryDialog({
  category,
  subcategories,
  allCategories,
  onClose,
}: {
  category: CategoryRead;
  subcategories: CategoryRead[];
  allCategories: CategoryRead[];
  onClose: () => void;
}) {
  const queryClient = useQueryClient();
  const [targetId, setTargetId] = useState<number | null>(null);
  const [mergeChildren, setMergeChildren] = useState<boolean>(
    subcategories.length > 0,
  );

  const blockedIds = useMemo(
    () => new Set([category.id, ...subcategories.map((s) => s.id)]),
    [category.id, subcategories],
  );
  const eligibleTargets = useMemo(
    () => allCategories.filter((c) => !blockedIds.has(c.id)),
    [allCategories, blockedIds],
  );
  const pickedTarget = useMemo(
    () => eligibleTargets.find((c) => c.id === targetId) ?? null,
    [eligibleTargets, targetId],
  );

  const targetIsSubcategory = pickedTarget?.parent_id != null;
  const effectiveMergeChildren =
    subcategories.length > 0 && (mergeChildren || targetIsSubcategory);

  const childTxnSum = subcategories.reduce(
    (sum, s) => sum + (s.direct_txn_count ?? s.txn_count ?? 0),
    0,
  );
  const childRuleSum = subcategories.reduce(
    (sum, s) => sum + (s.direct_rule_count ?? s.rule_count ?? 0),
    0,
  );
  const affectedTxnCount = effectiveMergeChildren
    ? category.direct_txn_count != null
      ? category.direct_txn_count + childTxnSum
      : (category.txn_count ?? 0)
    : (category.direct_txn_count ?? category.txn_count ?? 0);
  const affectedRuleCount = effectiveMergeChildren
    ? category.direct_rule_count != null
      ? category.direct_rule_count + childRuleSum
      : (category.rule_count ?? 0)
    : (category.direct_rule_count ?? category.rule_count ?? 0);

  const mutation = useMutation({
    mutationFn: () =>
      mergeCategory(category.id, {
        target_category_id: targetId as number,
        merge_children: effectiveMergeChildren,
      }),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["categories"] });
      queryClient.invalidateQueries({ queryKey: ["dashboards"] });
      queryClient.invalidateQueries({ queryKey: ["transactions"] });
      invalidateRules(queryClient);
      onClose();
    },
  });

  return (
    <Dialog open onOpenChange={(open) => (open ? null : onClose())}>
      <DialogContent className="max-w-sm">
        <DialogHeader>
          <DialogTitle>Merge {category.name}</DialogTitle>
          <DialogDescription>
            Move transactions and learned auto-tag rules from{" "}
            <span className="font-semibold text-foreground">
              {category.name}
            </span>{" "}
            into another active category, then archive{" "}
            <span className="font-semibold text-foreground">
              {category.name}
            </span>
            .
          </DialogDescription>
        </DialogHeader>

        <Field label="Merge into">
          <CategorySelector
            value={targetId}
            onChange={setTargetId}
            categories={eligibleTargets}
            kind={category.kind}
            optional
            placeholder="Pick destination category"
          />
        </Field>

        {subcategories.length > 0 ? (
          <label className="mt-2 flex items-start gap-2 rounded-md border border-border/80 bg-muted/25 px-3 py-2 text-[12px]">
            <input
              type="checkbox"
              className="mt-0.5 accent-primary"
              checked={effectiveMergeChildren}
              disabled={targetIsSubcategory}
              onChange={(e) => setMergeChildren(e.target.checked)}
            />
            <span>
              Also merge {subcategories.length}{" "}
              {subcategories.length === 1 ? "subcategory" : "subcategories"} (
              {subcategories.map((s) => s.name).join(", ")})
              {targetIsSubcategory ? (
                <span className="mt-0.5 block text-[11px] text-muted-foreground">
                  Required when merging into a subcategory.
                </span>
              ) : null}
            </span>
          </label>
        ) : null}

        <div className="mt-2 rounded-md border border-border/80 bg-muted/30 px-3 py-2.5 text-[12px]">
          <p className="font-medium text-foreground">Merge impact preview</p>
          <p className="mt-1 text-muted-foreground tabular-nums">
            <span className="font-medium text-foreground">{affectedTxnCount}</span>{" "}
            {affectedTxnCount === 1 ? "transaction" : "transactions"} and{" "}
            <span className="font-medium text-foreground">{affectedRuleCount}</span>{" "}
            auto-tag {affectedRuleCount === 1 ? "rule" : "rules"} will move
            {pickedTarget ? (
              <>
                {" "}
                into{" "}
                <span className="font-medium text-foreground">
                  {pickedTarget.name}
                </span>
              </>
            ) : null}
            .
          </p>
          <p className="mt-1 text-[11px] text-muted-foreground">
            Confirmed counts shown; unconfirmed staged rows in this category
            will also move.
          </p>
        </div>

        {category.role === "investment_transfer" &&
        category.parent_id == null ? (
          <p className="mt-2 rounded-md border border-amber-500/30 bg-amber-500/10 px-3 py-2 text-[11px] text-amber-800 dark:text-amber-300">
            Investment imports route transfers to &ldquo;Investments &amp;
            Savings&rdquo;; merging it away will cause future investment imports
            to recreate it.
          </p>
        ) : null}

        {mutation.isError ? (
          <p className="mt-2 text-[12px] text-neg">
            {mutation.error instanceof ApiError
              ? mutation.error.detail
              : "Couldn’t merge — try again."}
          </p>
        ) : null}

        <DialogFooter className="mt-3">
          <Button
            variant="ghost"
            className="h-8 px-3 text-[12.5px]"
            onClick={onClose}
            disabled={mutation.isPending}
          >
            Cancel
          </Button>
          <Button
            className="h-8 px-3 text-[12.5px]"
            onClick={() => mutation.mutate()}
            disabled={targetId == null || mutation.isPending}
          >
            {mutation.isPending ? "Merging…" : "Merge category"}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

function ArchiveConfirm({
  category,
  subcategories,
  allCategories,
  onClose,
}: {
  category: CategoryRead;
  subcategories: CategoryRead[];
  allCategories: CategoryRead[];
  onClose: () => void;
}) {
  const queryClient = useQueryClient();
  const [reassignTo, setReassignTo] = useState<number | null>(null);
  const archivedIds = new Set([category.id, ...subcategories.map((s) => s.id)]);
  const targets = allCategories.filter((c) => !archivedIds.has(c.id));
  const mutation = useMutation({
    mutationFn: () =>
      deleteCategory(category.id, reassignTo != null ? { reassignTo } : undefined),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["categories"] });
      queryClient.invalidateQueries({ queryKey: ["dashboards"] });
      if (reassignTo != null) queryClient.invalidateQueries({ queryKey: ["transactions"] });
      invalidateRules(queryClient);
      onClose();
    },
  });

  const hasSubcategories = subcategories.length > 0;

  return (
    <Dialog open onOpenChange={(open) => (open ? null : onClose())}>
      <DialogContent className="max-w-sm">
        <DialogHeader>
          <DialogTitle>Archive {category.name}?</DialogTitle>
          <DialogDescription>
            {hasSubcategories ? (
              <>
                Archiving{" "}
                <span className="font-semibold text-foreground">
                  {category.name}
                </span>{" "}
                will also archive its{" "}
                <span className="font-semibold text-foreground">
                  {subcategories.length}
                </span>{" "}
                child{" "}
                {subcategories.length === 1 ? "subcategory" : "subcategories"} (
                {subcategories.map((s) => s.name).join(", ")}).
                <br />
                <br />
                Merchant auto-tag rules will stop applying while archived.{" "}
                {reassignTo != null
                  ? "Their transactions will move to the category you pick below."
                  : "Existing transactions will keep their historical categories."}
              </>
            ) : (
              <>
                It will be removed from active category lists and its merchant
                auto-tag rules will stop applying.{" "}
                {reassignTo != null
                  ? "Its transactions will move to the category you pick below."
                  : "Existing transactions will keep this category."}
              </>
            )}
          </DialogDescription>
        </DialogHeader>
        <Field label="Move its transactions to">
          <CategorySelector
            value={reassignTo}
            onChange={setReassignTo}
            categories={targets}
            kind={category.kind}
            optional
            placeholder="Don't move them"
          />
        </Field>
        {mutation.isError ? (
          <p className="text-[12px] text-neg">
            {mutation.error instanceof ApiError
              ? mutation.error.detail
              : "Couldn’t archive — try again."}
          </p>
        ) : null}
        <DialogFooter>
          <Button
            variant="ghost"
            className="h-8 px-3 text-[12.5px]"
            onClick={onClose}
            disabled={mutation.isPending}
          >
            Cancel
          </Button>
          <Button
            variant="destructive"
            className="h-8 px-3 text-[12.5px]"
            onClick={() => mutation.mutate()}
            disabled={mutation.isPending}
          >
            {mutation.isPending ? "Archiving…" : "Archive"}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
