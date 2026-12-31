import { ph, plural, t } from "@lingui/core/macro";
import { Trans } from "@lingui/react/macro";
import { useEffect, useState, useRef } from "react";
import { Link, useSearchParams } from "react-router-dom";
import {
  ChevronRight,
  LayoutGrid,
  LayoutList,
  Search as SearchIcon,
  Settings,
} from "lucide-react";
import PageShell from "@/components/layout/PageShell";
import { Button } from "@/components/ui/button";
import { Callout } from "@/components/ui/callout";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import {
  DEFAULT_SEARCH_PAGE_SIZE,
  SEARCH_PAGE_SIZES,
  useLookFurther,
  useSearchComics,
  useSearchManga,
} from "@/hooks/useSearch";
import { useContentSources } from "@/hooks/useContentSources";
import SearchResultsTable from "@/components/search/SearchResultsTable";
import SearchResultsGrid from "@/components/search/SearchResultsGrid";
import { Skeleton } from "@/components/ui/skeleton";
import EmptyState from "@/components/ui/EmptyState";
import { cn } from "@/lib/utils";
import { forgetMissingAdds, startSearchVisit } from "@/lib/seriesAdds";
import { SEGMENTED_GROUP, SEGMENTED_ITEM } from "@/lib/segmented";
import { DataTableFooter } from "@/components/data-table/DataTableFooter";
import type { ContentType, SearchResult } from "@/types/entities";

const SEARCH_VIEW_KEY = "comicarr-search-view";

type SearchView = "list" | "grid";

function readSavedView(): SearchView {
  try {
    return localStorage.getItem(SEARCH_VIEW_KEY) === "grid" ? "grid" : "list";
  } catch {
    // Blocked storage falls back to list.
    return "list";
  }
}

interface SortOption {
  value: string;
  label: string;
}

const COMIC_SORT_OPTIONS = (): SortOption[] => [
  { value: "relevance", label: t`Relevance` },
  { value: "year_desc", label: t`Year (Newest)` },
  { value: "year_asc", label: t`Year (Oldest)` },
  { value: "name_asc", label: t`Name (A-Z)` },
  { value: "name_desc", label: t`Name (Z-A)` },
  { value: "issues_desc", label: t`Most Issues` },
  { value: "issues_asc", label: t`Fewest Issues` },
];

const MANGA_SORT_OPTIONS = (): SortOption[] => [
  { value: "relevance", label: t`Relevance` },
  { value: "year_desc", label: t`Year (Newest)` },
  { value: "year_asc", label: t`Year (Oldest)` },
  { value: "name_asc", label: t`Name (A-Z)` },
  { value: "name_desc", label: t`Name (Z-A)` },
  { value: "follows", label: t`Most Followed` },
  { value: "latest", label: t`Latest Upload` },
];

const SORT_OPTIONS: Record<ContentType, SortOption[]> = {
  comic: COMIC_SORT_OPTIONS(),
  manga: MANGA_SORT_OPTIONS(),
};

const comicSortMapping: Record<string, string | null> = {
  relevance: null,
  year_desc: "start_year:desc",
  year_asc: "start_year:asc",
  issues_desc: "count_of_issues:desc",
  issues_asc: "count_of_issues:asc",
  name_asc: "name:asc",
  name_desc: "name:desc",
};

const mangaSortMapping: Record<string, string> = {
  relevance: "relevance",
  year_desc: "year_desc",
  year_asc: "year_asc",
  name_asc: "title_asc",
  name_desc: "title_desc",
  follows: "follows",
  latest: "latest",
};

/** How many more results one press of the button looks through: two requests. */
const FURTHER_RESULTS = 200;

const rowIds = (data?: { results: SearchResult[] }) =>
  data?.results.map((row) => row.comicid).join();

export default function SearchPage() {
  const [searchParams, setSearchParams] = useSearchParams();
  const { comicsEnabled, comicsConfigured, mangaEnabled, isLoaded } =
    useContentSources();

  const urlQuery = searchParams.get("q") || "";
  const urlPage = parseInt(searchParams.get("page") || "1") || 1;
  const urlSort = searchParams.get("sort") || "relevance";
  const urlSize =
    SEARCH_PAGE_SIZES.find(
      (size) => String(size) === searchParams.get("size"),
    ) ?? DEFAULT_SEARCH_PAGE_SIZE;
  const rawView = searchParams.get("view");
  const view: SearchView =
    rawView === "grid" || rawView === "list" ? rawView : readSavedView();
  const isGridView = view === "grid";

  const rawType = searchParams.get("type");
  const urlType: ContentType | null =
    rawType === "manga" ? "manga" : rawType === "comic" ? "comic" : null;
  // Falling back early flipped a reloaded ?type=manga page to Comics (#1497).
  const searchMode: ContentType = urlType
    ? !isLoaded
      ? urlType
      : urlType === "manga" && !mangaEnabled
        ? "comic"
        : urlType === "comic" && !comicsEnabled
          ? "manga"
          : urlType
    : comicsEnabled
      ? "comic"
      : "manga";

  useEffect(startSearchVisit, []);

  const [searchQuery, setSearchQuery] = useState(urlQuery);
  // The sidebar can start another search while this page is open.
  const [searchedQuery, setSearchedQuery] = useState(urlQuery);
  if (searchedQuery !== urlQuery) {
    setSearchedQuery(urlQuery);
    setSearchQuery(urlQuery);
  }
  const resultsRef = useRef<HTMLDivElement>(null);
  const inputRef = useRef<HTMLInputElement>(null);

  const comicApiSort = comicSortMapping[urlSort] ?? urlSort;
  const mangaApiSort = mangaSortMapping[urlSort] || "relevance";

  const comicSearch = useSearchComics(
    searchMode === "comic" ? urlQuery : "",
    urlPage,
    comicApiSort,
    urlSize,
  );
  const mangaSearch = useSearchManga(
    searchMode === "manga" ? urlQuery : "",
    urlPage,
    mangaApiSort,
    urlSize,
  );
  const activeSearch = searchMode === "manga" ? mangaSearch : comicSearch;
  const {
    data: latest,
    dataUpdatedAt,
    error: failure,
    isLoading,
  } = activeSearch;
  useEffect(() => {
    const missing = latest?.results.filter((row) => !row.in_library) ?? [];
    void forgetMissingAdds(
      missing.map((row) => row.comicid ?? row.id),
      dataUpdatedAt,
    );
  }, [latest, dataUpdatedAt]);
  // A request that fails while the rest is read must not take away the rows.
  const error = latest?.sorting ? null : failure;
  const sorting =
    latest?.sorting && failure
      ? { ...latest.sorting, error: failure.message }
      : latest?.sorting;
  // While the server reads the results to sort them, each answer can move rows.
  // From the moment the user points at, taps, scrolls or tabs into the list its
  // rows stay, and a button brings the newer ones.
  const listKey = JSON.stringify([
    searchMode,
    urlQuery,
    urlSort,
    urlSize,
    urlPage,
  ]);
  const lookFurther = useLookFurther();
  // Another search can start while the rest of this one is read.
  const isThisSearch =
    lookFurther.variables?.query === urlQuery &&
    lookFurther.variables.sortBy === comicApiSort &&
    lookFurther.variables.limit === urlSize;
  const isLookingFurther = isThisSearch && lookFurther.isPending;
  const furtherError = isThisSearch ? lookFurther.error?.message : undefined;
  const lookedThrough = latest?.looked_through;
  const [kept, setKept] = useState<{ key: string; data: typeof latest }>();
  if (kept && kept.key !== listKey) setKept(undefined);
  const data = kept?.key === listKey && latest ? kept.data : latest;
  const hasNewerRows = rowIds(data) !== rowIds(latest);
  const keepRows = () => {
    if ((sorting || isLookingFurther) && !kept && searchResults.length > 0)
      setKept({ key: listKey, data: latest });
  };
  const searchResults = data?.results || [];
  // A look through more results changes no page number.
  const pagination =
    sorting || (hasNewerRows && urlSort !== "relevance")
      ? undefined
      : latest?.pagination;
  // Until then the header keeps the room for its counts free, so that they don't
  // move the rows when they appear.
  const headerCounts = latest?.pagination;
  const headerCountsClass = pagination ? "" : "invisible";
  // Kept rows were sorted among the results of their time.
  const read = (hasNewerRows ? data : latest)?.sorting?.read ?? 0;
  const sortingNote = sorting
    ? sorting.error
      ? t`Sorted among the ${ph({ read })} of ${ph({ total: sorting.total })} results that were read. ${ph({ reason: sorting.error })}`
      : t`Sorted among the ${ph({ read })} of ${ph({ total: sorting.total })} results read so far.`
    : hasNewerRows
      ? urlSort === "relevance"
        ? t`A better order is ready.`
        : t`All results are read.`
      : null;
  const furtherNote =
    lookedThrough && latest && !sortingNote
      ? (furtherError ??
        t`Looked for series called "${ph({ name: latest.loosened?.name ?? urlQuery })}" in ${ph({ read: lookedThrough })} of ${ph({ total: latest.pagination.total })} results.`)
      : null;
  const loosened = latest?.loosened;
  const loosenedNote = loosened
    ? t`Nothing found for "${urlQuery}". Showing results for "${ph({ name: loosened.name })}".`
    : null;
  const sortOptions = SORT_OPTIONS[searchMode];

  const handleSearch = (e: React.FormEvent<HTMLFormElement>) => {
    e.preventDefault();
    if (searchQuery.trim().length > 2) {
      setSearchParams({
        q: searchQuery.trim(),
        page: "1",
        sort: urlSort,
        size: String(urlSize),
        type: searchMode,
        view,
      });
    }
  };

  const handleSearchModeChange = (newMode: ContentType) => {
    const validSorts = SORT_OPTIONS[newMode].map((o) => o.value);
    const newSort = validSorts.includes(urlSort) ? urlSort : "relevance";
    const params: Record<string, string> = {
      type: newMode,
      sort: newSort,
      size: String(urlSize),
      page: "1",
      view,
    };
    if (urlQuery) params.q = urlQuery;
    setSearchParams(params);
  };

  const handlePageChange = (newPage: number) => {
    const params: Record<string, string> = Object.fromEntries(searchParams);
    params.page = newPage.toString();
    setSearchParams(params);
    resultsRef.current?.scrollTo({ top: 0, behavior: "smooth" });
  };

  const handleSortChange = (value: string) => {
    const params: Record<string, string> = Object.fromEntries(searchParams);
    params.sort = value;
    params.page = "1";
    setSearchParams(params);
  };

  const handlePageSizeChange = (size: number) => {
    const params: Record<string, string> = Object.fromEntries(searchParams);
    params.size = String(size);
    params.page = "1";
    setSearchParams(params);
  };

  const handleViewChange = (newView: SearchView) => {
    try {
      localStorage.setItem(SEARCH_VIEW_KEY, newView);
    } catch {
      // Blocked storage must not stop the view change.
    }
    const params: Record<string, string> = Object.fromEntries(searchParams);
    params.view = newView;
    setSearchParams(params, { replace: true });
  };

  const totalPages = pagination
    ? Math.ceil(pagination.total / pagination.limit)
    : 0;
  // Also counts the page we're on: it can lie past the end the provider reports.
  const pageCount = Math.max(totalPages, urlPage);
  // A page can come back empty when everything on it was filtered out.
  const hasRows = searchResults.length > 0;
  const startIndex = headerCounts && hasRows ? headerCounts.offset + 1 : 0;
  const endIndex =
    headerCounts && hasRows
      ? headerCounts.offset +
        // The first page can have more rows: series from later pages on top.
        Math.min(headerCounts.returned ?? 0, headerCounts.limit)
      : 0;

  const showBothTabs = comicsEnabled && mangaEnabled;

  const resultCount = headerCounts?.total ?? 0;
  const providerNotes = {
    comicvine: t`Searched ComicVine`,
    metron: t`Searched Metron`,
    mangadex: t`Searched MangaDex`,
    myanimelist: t`Searched MyAnimeList`,
  };
  const providerNote = latest?.searched && providerNotes[latest.searched];

  return (
    <PageShell scroll="own" className="overflow-hidden">
      <div data-testid="page-header" className="shrink-0 px-8 pt-5">
        <nav
          aria-label={t`Breadcrumb`}
          className="mb-5 flex items-center gap-2 text-[13px] text-foreground-2"
        >
          <Link to="/library" className="hover:text-foreground">
            <Trans>Library</Trans>
          </Link>
          <span className="text-muted-foreground">/</span>
          <span className="text-foreground">
            <Trans>Add a series</Trans>
          </span>
        </nav>
        <h1 className="text-2xl font-semibold leading-tight tracking-tight">
          <Trans>Add a series</Trans>
        </h1>
        <p data-testid="page-header-meta" role="status" className="sr-only">
          {urlQuery
            ? isLoading || (sorting && !sorting.error)
              ? t`searching "${urlQuery}"…`
              : (sortingNote ??
                (isLookingFurther ? t`Looking…` : furtherError) ??
                loosenedNote ??
                plural(resultCount, {
                  one: `# result for "${urlQuery}"`,
                  other: `# results for "${urlQuery}"`,
                }))
            : t`find comics and manga to add`}
        </p>

        <form onSubmit={handleSearch} className="mt-5">
          <label className="flex h-10 items-center gap-3 rounded-lg border border-border-strong bg-surface-1 px-3.5 transition-[border-color,box-shadow] focus-within:border-primary focus-within:ring-2 focus-within:ring-primary/25">
            <SearchIcon className="size-4 shrink-0 text-muted-foreground" />
            <input
              ref={inputRef}
              autoFocus={!urlQuery}
              aria-label={
                searchMode === "manga" ? t`Search manga` : t`Search comics`
              }
              placeholder={
                searchMode === "manga"
                  ? t`Search manga by title, or paste a ComicVine or MangaDex link`
                  : t`Search comics by title, or paste a ComicVine or MangaDex link`
              }
              value={searchQuery}
              onChange={(e) => setSearchQuery(e.target.value)}
              className="min-w-0 flex-1 bg-transparent text-[15px] text-foreground outline-none placeholder:text-muted-foreground"
            />
            {urlQuery && !isLoading && pagination && (
              <span className="mono-meta shrink-0">
                <Trans>{resultCount} results</Trans>
              </span>
            )}
            <Button
              type="submit"
              size="sm"
              variant="outline"
              disabled={searchQuery.trim().length < 3}
              title={
                searchQuery.trim().length < 3
                  ? t`Type at least 3 characters`
                  : undefined
              }
            >
              <Trans>Search</Trans>
            </Button>
          </label>
        </form>
        {isLoaded && searchMode === "comic" && !comicsConfigured && (
          <Callout
            tone="warning"
            className="mt-3 text-[13px]"
            data-testid="search-missing-key"
          >
            <Trans>
              Comic search needs a Comic Vine API key.{" "}
              <Link
                to="/settings?section=api"
                className="font-medium underline underline-offset-2"
              >
                Add it in Sources and keys
              </Link>
            </Trans>
          </Callout>
        )}

        <div className="flex flex-wrap items-center gap-3 border-b border-border-subtle py-4">
          {showBothTabs && (
            <div
              role="group"
              aria-label={t`Content kind`}
              className={SEGMENTED_GROUP}
            >
              {(["comic", "manga"] as const).map((mode) => (
                <button
                  key={mode}
                  type="button"
                  aria-pressed={searchMode === mode}
                  onClick={() => handleSearchModeChange(mode)}
                  className={SEGMENTED_ITEM}
                >
                  {mode === "manga" ? t`Manga` : t`Comics`}
                  {searchMode === mode && urlQuery && headerCounts && (
                    <span className={cn("mono-meta", headerCountsClass)}>
                      {resultCount}
                    </span>
                  )}
                </button>
              ))}
            </div>
          )}
          {urlQuery && headerCounts && !isLoading && (
            <span className={cn("mono-meta", headerCountsClass)}>
              {t`${startIndex}–${endIndex} of ${ph({ total: headerCounts.total })}`}
            </span>
          )}
          <div className="ms-auto flex items-center gap-3">
            {urlQuery && headerCounts && !error && !isLoading && (
              <span className="hidden text-[13px] text-foreground-2 md:inline">
                {providerNote}
              </span>
            )}
            <Select value={urlSort} onValueChange={handleSortChange}>
              <SelectTrigger
                aria-label={t`Sort results`}
                className="h-8 w-[150px] text-[13px]"
              >
                <SelectValue>
                  {(value: string) =>
                    sortOptions.find((o) => o.value === value)?.label ?? value
                  }
                </SelectValue>
              </SelectTrigger>
              <SelectContent>
                {sortOptions.map((option) => (
                  <SelectItem key={option.value} value={option.value}>
                    {option.label}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
            <div role="group" aria-label={t`View`} className={SEGMENTED_GROUP}>
              <button
                type="button"
                onClick={() => handleViewChange("list")}
                aria-pressed={!isGridView}
                aria-label={t`List view`}
                className={SEGMENTED_ITEM}
              >
                <LayoutList className="size-3.5" />
              </button>
              <button
                type="button"
                onClick={() => handleViewChange("grid")}
                aria-pressed={isGridView}
                aria-label={t`Grid view`}
                className={SEGMENTED_ITEM}
              >
                <LayoutGrid className="size-3.5" />
              </button>
            </div>
          </div>
        </div>
      </div>

      {/* Results area — full-bleed, and the only thing that scrolls. */}
      <div
        ref={resultsRef}
        className="flex-1 min-h-0 overflow-auto"
        onPointerDown={keepRows}
        onPointerMove={keepRows}
        onScroll={keepRows}
        onFocus={keepRows}
      >
        {isLoading &&
          (isGridView ? (
            <div className="grid grid-cols-2 sm:grid-cols-3 md:grid-cols-4 lg:grid-cols-5 xl:grid-cols-6 gap-4 px-8 py-4">
              {[...Array(12)].map((_, i) => (
                <div key={i} className="space-y-2">
                  <Skeleton className="aspect-[2/3] w-full rounded-lg" />
                  <Skeleton className="h-4 w-3/4" />
                  <Skeleton className="h-3 w-1/2" />
                </div>
              ))}
            </div>
          ) : (
            <div className="px-8 py-4 space-y-2">
              {[0, 1, 2, 3, 4].map((i) => (
                <Skeleton key={i} className="h-14" />
              ))}
            </div>
          ))}

        {error && (
          <div className="px-8 py-6">
            {searchMode === "comic" && !comicsConfigured ? (
              <EmptyState
                variant="custom"
                icon={Settings}
                eyebrow={t`PROVIDER · NOT CONFIGURED`}
                title={t`Comic Vine API key required`}
                description={t`Add a Comic Vine API key in Settings → Sources and keys to search comics.`}
                action={{
                  label: t`Open Sources and keys`,
                  to: "/settings?section=api",
                }}
              />
            ) : (
              <EmptyState
                variant="custom"
                eyebrow={t`SEARCH · ERROR`}
                title={t`Search failed`}
                description={error.message}
              />
            )}
          </div>
        )}

        {!isLoading &&
          !error &&
          !sorting &&
          urlQuery &&
          searchResults.length === 0 && (
            <div className="px-8 py-6">
              <EmptyState
                variant="search"
                eyebrow={t`SEARCH · NO MATCH`}
                description={t`No results for "${urlQuery}". Try a different query or check spelling.`}
              />
            </div>
          )}

        {!isLoading && !error && loosenedNote && (
          <p className="px-8 pt-3 text-[13px] text-foreground-2">
            {loosenedNote}
          </p>
        )}

        {!isLoading && !error && searchResults.length > 0 && isGridView && (
          <SearchResultsGrid results={searchResults} contentType={searchMode} />
        )}

        {!isLoading && !error && searchResults.length > 0 && !isGridView && (
          <SearchResultsTable
            results={searchResults}
            contentType={searchMode}
          />
        )}

        {!isLoading && !error && searchResults.length > 0 && (
          <p className="flex flex-wrap items-center gap-x-3 gap-y-1 px-8 py-6 text-[13px] text-muted-foreground">
            <Trans>
              Not finding it? Search by ComicVine or MangaDex ID, or paste a
              link.
            </Trans>
            <button
              type="button"
              onClick={() => {
                setSearchQuery("");
                inputRef.current?.focus();
              }}
              className="inline-flex items-center gap-0.5 font-medium text-foreground hover:text-foreground-2"
            >
              <Trans>Search by ID</Trans>
              <ChevronRight className="size-3.5 text-muted-foreground" />
            </button>
          </p>
        )}

        {!urlQuery && (
          <div className="px-8 py-6">
            <EmptyState
              variant="custom"
              icon={SearchIcon}
              eyebrow={t`SEARCH · READY`}
              title={
                searchMode === "manga"
                  ? t`Find manga to add`
                  : t`Find comics to add`
              }
              description={t`Type at least 3 characters to search across your configured providers.`}
            />
          </div>
        )}
      </div>

      {/* Stands where the pager will be, so that it never moves the rows. */}
      {sortingNote && (
        <div className="flex shrink-0 flex-wrap items-center gap-x-3 gap-y-1 border-t border-border-subtle bg-background px-8 py-1.5 text-[13px] text-foreground-2">
          <span>{sortingNote}</span>
          {hasNewerRows && (
            <Button
              type="button"
              size="sm"
              variant="outline"
              onClick={() => {
                setKept(undefined);
                // The button goes away: leave the keyboard at the list.
                const list = resultsRef.current;
                if (list) {
                  if (urlSort === "relevance") list.scrollTop = 0;
                  list.tabIndex = -1;
                  list.focus({ preventScroll: true });
                }
              }}
            >
              {sorting ? t`Update list` : t`Show them in order`}
            </Button>
          )}
        </div>
      )}

      {/* Below the rows, so that it never moves them. */}
      {furtherNote && !error && lookedThrough && (
        <div className="flex shrink-0 flex-wrap items-center gap-x-3 gap-y-1 border-t border-border-subtle bg-background px-8 py-1.5 text-[13px] text-foreground-2">
          <span>{furtherNote}</span>
          <Button
            type="button"
            size="sm"
            variant="outline"
            aria-disabled={isLookingFurther}
            onClick={() => {
              if (isLookingFurther) return;
              // Whoever has scrolled down would not see what comes on top.
              setKept(
                resultsRef.current?.scrollTop
                  ? { key: listKey, data: latest }
                  : undefined,
              );
              lookFurther.mutate({
                query: urlQuery,
                sortBy: comicApiSort,
                limit: urlSize,
                read: lookedThrough + FURTHER_RESULTS,
              });
            }}
          >
            {isLookingFurther ? t`Looking…` : t`Look in more results`}
          </Button>
        </div>
      )}

      {/* Pager — sibling of the scroll region, so it rides the viewport edge. */}
      {!isLoading && !error && (hasRows || pageCount > 1) && pagination && (
        <DataTableFooter
          start={startIndex}
          end={endIndex}
          total={pagination.total}
          page={urlPage}
          pageCount={pageCount}
          onPrevPage={() =>
            handlePageChange(Math.min(urlPage - 1, Math.max(totalPages, 1)))
          }
          onNextPage={() => handlePageChange(urlPage + 1)}
          pageSize={urlSize}
          pageSizeOptions={SEARCH_PAGE_SIZES}
          onPageSizeChange={handlePageSizeChange}
        />
      )}
    </PageShell>
  );
}
