import { ph, plural, t } from "@lingui/core/macro";
import { Trans } from "@lingui/react/macro";
import { useEffect, useRef, useState, type RefObject } from "react";
import { Search, Check, Loader2 } from "lucide-react";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { useSearchComics, useSearchManga } from "@/hooks/useSearch";
import { useContentSources } from "@/hooks/useContentSources";
import {
  detectImportSearchMode,
  getImportGroupTypeLabel,
  getImportIssueRange,
} from "@/lib/importUtils";
import type { ImportGroup, SearchResult } from "@/types";

interface MatchModalProps {
  isOpen: boolean;
  onClose: () => void;
  importGroup: ImportGroup | null;
  onMatch: (comicId: string, comicName: string, addMissing: boolean) => void;
  isMatching?: boolean;
  triggerRowId?: string | null;
  triggerElement?: HTMLElement | null;
}

function resolveFocusTarget(
  trigger: HTMLElement | null,
  rowId?: string | null,
): HTMLElement | null {
  if (trigger?.isConnected) return trigger;
  if (!rowId) return null;
  const matches = document.querySelectorAll<HTMLElement>("[data-import-match]");
  for (const node of matches) {
    if (node.getAttribute("data-import-match") === rowId) return node;
  }
  return null;
}

function MatchModalContent({
  importGroup,
  onClose,
  onMatch,
  isMatching = false,
  finalFocus,
  triggerRowId,
}: Omit<MatchModalProps, "isOpen"> & {
  finalFocus: RefObject<HTMLElement | null>;
}) {
  const searchMode = detectImportSearchMode(importGroup);
  const { mangaEnabled, isLoaded } = useContentSources();
  const mangaLoading = searchMode === "manga" && !isLoaded;
  const mangaBlocked = isLoaded && searchMode === "manga" && !mangaEnabled;
  const mangaSearchEnabled = searchMode === "manga" && isLoaded && mangaEnabled;

  const initialQuery = importGroup?.ComicName || "";
  const [searchQuery, setSearchQuery] = useState(initialQuery);
  const [selectedComic, setSelectedComic] = useState<SearchResult | null>(null);
  const addMissing = Boolean(selectedComic && !selectedComic.in_library);

  const comicSearch = useSearchComics(
    searchMode === "comic" ? searchQuery : "",
    1,
  );
  const mangaSearch = useSearchManga(mangaSearchEnabled ? searchQuery : "", 1);

  const {
    data: searchData,
    isFetching: isSearching,
    error: searchError,
  } = searchMode === "manga" ? mangaSearch : comicSearch;

  const canMatch =
    !!selectedComic &&
    !isSearching &&
    !searchError &&
    !mangaBlocked &&
    !mangaLoading &&
    !!searchData?.results.includes(selectedComic);

  const handleMatch = () => {
    if (canMatch && selectedComic && !isMatching) {
      const comicId = selectedComic.comicid || selectedComic.id;
      const comicName = selectedComic.comicname || selectedComic.name;
      onMatch(comicId, comicName, addMissing);
    }
  };

  const placeholder =
    searchMode === "manga"
      ? t`Search for a manga series...`
      : t`Search for a comic series...`;
  const fileCount = importGroup?.FileCount ?? importGroup?.files.length ?? 0;
  const matchContext = importGroup
    ? [
        getImportGroupTypeLabel(importGroup),
        plural(fileCount, { one: "# file", other: "# files" }),
        getImportIssueRange(importGroup),
      ].filter(Boolean)
    : [];
  const matchDescription = importGroup
    ? `${importGroup.ComicName}${importGroup.Volume ? ` (${importGroup.Volume})` : ""} - ${matchContext.join(" | ")}`
    : undefined;

  return (
    <DialogContent
      className="max-h-[80vh] max-w-2xl gap-0 overflow-hidden p-0 sm:rounded-lg"
      finalFocus={() => resolveFocusTarget(finalFocus.current, triggerRowId)}
    >
      <DialogHeader className="space-y-1 border-b border-border p-4 pe-12 text-start">
        <DialogTitle>
          <Trans>Match Import</Trans>
        </DialogTitle>
        {matchDescription && (
          <DialogDescription>{matchDescription}</DialogDescription>
        )}
      </DialogHeader>

      <div className="border-b border-border p-4">
        <div className="relative">
          <Search className="absolute start-3 top-1/2 h-4 w-4 -translate-y-1/2 text-muted-foreground" />
          <Input
            placeholder={placeholder}
            value={searchQuery}
            onChange={(e) => {
              setSelectedComic(null);
              setSearchQuery(e.target.value);
            }}
            aria-label={t`Search series`}
            aria-describedby={
              searchMode === "comic" ? "match-search-help" : undefined
            }
            className="ps-10"
            autoFocus
            disabled={mangaBlocked || mangaLoading || isMatching}
          />
        </div>
        {searchMode === "comic" && (
          <p
            id="match-search-help"
            className="mt-2 text-sm text-muted-foreground"
          >
            <Trans>
              Search by name, or paste a ComicVine volume or issue ID
              (4050-12345 or 4000-12345), a link to either, or a Metron series
              URL.
            </Trans>
          </p>
        )}
      </div>

      <div className="max-h-[400px] overflow-y-auto p-4">
        {mangaLoading && (
          <div className="flex items-center justify-center py-8">
            <Loader2 className="h-6 w-6 animate-spin text-muted-foreground" />
            <span className="ms-2 text-muted-foreground">
              <Trans>Loading...</Trans>
            </span>
          </div>
        )}

        {mangaBlocked && (
          <div className="py-8 text-center text-muted-foreground">
            <Trans>
              Manga search requires MangaDex or MyAnimeList to be enabled in
              Settings.
            </Trans>
          </div>
        )}

        {!mangaBlocked && !mangaLoading && isSearching && (
          <div className="flex items-center justify-center py-8">
            <Loader2 className="h-6 w-6 animate-spin text-muted-foreground" />
            <span className="ms-2 text-muted-foreground">
              <Trans>Searching...</Trans>
            </span>
          </div>
        )}

        {!mangaBlocked && !mangaLoading && searchError && (
          <div className="py-8 text-center text-destructive">
            {t`Error searching: ${ph({ error: searchError.message })}`}
          </div>
        )}

        {!mangaBlocked &&
          !mangaLoading &&
          !isSearching &&
          !searchError &&
          searchData?.results &&
          searchData.results.length === 0 && (
            <div className="py-8 text-center text-muted-foreground">
              <Trans>No results found. Try a different search term.</Trans>
            </div>
          )}

        {!mangaBlocked &&
          !mangaLoading &&
          !isSearching &&
          !searchError &&
          searchData?.results &&
          searchData.results.length > 0 && (
            <div className="space-y-2">
              {searchData.results.map((result) => {
                const comicId = result.comicid || result.id;
                const isSelected =
                  !!selectedComic &&
                  (selectedComic.comicid || selectedComic.id) === comicId;

                return (
                  <button
                    key={comicId}
                    type="button"
                    aria-pressed={isSelected}
                    onClick={() => setSelectedComic(result)}
                    disabled={isMatching}
                    className={`flex w-full items-center gap-3 rounded-lg border p-3 text-start transition-colors ${
                      isSelected
                        ? "border-primary bg-primary/10"
                        : "border-border hover:bg-muted/50"
                    }`}
                  >
                    <div className="h-16 w-12 flex-shrink-0 overflow-hidden rounded bg-muted">
                      {result.image || result.comicimage ? (
                        <img
                          src={result.image || result.comicimage || ""}
                          alt=""
                          className="h-full w-full object-cover"
                          onError={(e) => {
                            (e.target as HTMLImageElement).style.display =
                              "none";
                          }}
                        />
                      ) : (
                        <div className="flex h-full w-full items-center justify-center text-xs text-muted-foreground">
                          <Trans>N/A</Trans>
                        </div>
                      )}
                    </div>

                    <div className="min-w-0 flex-1">
                      <div className="truncate font-medium">
                        {result.comicname || result.name}
                      </div>
                      <div className="text-sm text-muted-foreground">
                        {result.comicyear || result.start_year}
                        {result.publisher && ` - ${result.publisher}`}
                      </div>
                      {result.count_of_issues && (
                        <div className="text-xs text-muted-foreground">
                          {plural(Number(result.count_of_issues), {
                            one: "# issue",
                            other: "# issues",
                          })}
                        </div>
                      )}
                    </div>

                    {isSelected && (
                      <Check className="h-5 w-5 flex-shrink-0 text-primary" />
                    )}

                    {result.in_library && (
                      <span className="rounded bg-status-active-bg px-2 py-1 text-xs text-foreground">
                        <Trans>In Library</Trans>
                      </span>
                    )}
                    {!result.in_library && (
                      <span className="text-xs text-muted-foreground">
                        <Trans>Will add unmonitored</Trans>
                      </span>
                    )}
                  </button>
                );
              })}
            </div>
          )}
      </div>

      {addMissing && selectedComic && (
        <div className="border-t border-border p-4 text-sm" role="status">
          <p>
            {t`Will add series: ${ph({
              series: selectedComic.comicname || selectedComic.name || "",
            })} (${ph({
              year:
                selectedComic.comicyear ||
                selectedComic.start_year ||
                t`Year unknown`,
            })}, ${ph({
              publisher: selectedComic.publisher || t`Publisher unknown`,
            })})`}
          </p>
          <p className="text-muted-foreground">
            <Trans>
              Added unmonitored. No downloads will start. Files stay pending
              until metadata and every issue are matched.
            </Trans>
          </p>
        </div>
      )}
      <DialogFooter className="border-t border-border bg-muted/30 p-4 sm:justify-end">
        <Button variant="outline" onClick={onClose} disabled={isMatching}>
          <Trans>Cancel</Trans>
        </Button>
        <Button onClick={handleMatch} disabled={!canMatch || isMatching}>
          {isMatching ? (
            <>
              <Loader2 className="me-2 h-4 w-4 animate-spin" />
              {addMissing ? t`Adding and importing...` : t`Matching...`}
            </>
          ) : addMissing ? (
            t`Add series and import`
          ) : (
            t`Match Selected`
          )}
        </Button>
      </DialogFooter>
    </DialogContent>
  );
}

export default function MatchModal({
  isOpen,
  onClose,
  importGroup,
  onMatch,
  isMatching = false,
  triggerRowId = null,
  triggerElement = null,
}: MatchModalProps) {
  const [keepMounted, setKeepMounted] = useState(isOpen);
  const [heldGroup, setHeldGroup] = useState(importGroup);
  const [heldRowId, setHeldRowId] = useState<string | null>(
    triggerRowId ?? null,
  );
  const triggerRef = useRef<HTMLElement | null>(null);
  const mounted = isOpen || keepMounted;

  if (isOpen && !keepMounted) {
    setKeepMounted(true);
  }
  if (importGroup && importGroup !== heldGroup) {
    setHeldGroup(importGroup);
  }
  if (triggerRowId && triggerRowId !== heldRowId) {
    setHeldRowId(triggerRowId);
  }

  useEffect(() => {
    if (triggerElement) {
      triggerRef.current = triggerElement;
    }
  }, [triggerElement]);

  useEffect(() => {
    if (isOpen) return undefined;
    const rememberTrigger = (event: FocusEvent) => {
      if (event.target instanceof HTMLElement) {
        triggerRef.current = event.target;
      }
    };
    document.addEventListener("focusin", rememberTrigger);
    return () => document.removeEventListener("focusin", rememberTrigger);
  }, [isOpen]);

  const displayedGroup = importGroup ?? heldGroup;
  const modalKey = displayedGroup
    ? `${displayedGroup.DynamicName}-${displayedGroup.Volume || "null"}`
    : "closed";

  return (
    <Dialog
      open={isOpen}
      onOpenChange={(open) => {
        if (isMatching) return;
        if (!open) {
          const trigger = triggerRef.current;
          const rowId = heldRowId;
          onClose();
          requestAnimationFrame(() => {
            resolveFocusTarget(trigger, rowId)?.focus();
          });
        }
      }}
      onOpenChangeComplete={(open) => {
        if (!open) setKeepMounted(false);
      }}
    >
      {mounted && displayedGroup ? (
        <MatchModalContent
          key={modalKey}
          importGroup={displayedGroup}
          onClose={onClose}
          onMatch={onMatch}
          isMatching={isMatching}
          finalFocus={triggerRef}
          triggerRowId={heldRowId}
        />
      ) : null}
    </Dialog>
  );
}
