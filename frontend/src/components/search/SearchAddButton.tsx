import { ph, t } from "@lingui/core/macro";
import { Trans } from "@lingui/react/macro";
import { useEffect, useRef, useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { ChevronRight, FolderPlus, Loader2, Plus } from "lucide-react";
import { useAddComic, useAddManga } from "@/hooks/useSearch";
import {
  acceptSeriesAdd,
  mayOpenSeries,
  moveOn,
  refuseSeriesAdd,
  startSeriesAdd,
  useSeriesAdd,
} from "@/lib/seriesAdds";
import { StatusDot } from "@/components/ui/status-dot";
import { useToast } from "@/components/ui/toast";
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
import { Label } from "@/components/ui/label";
import type { SearchResult, ContentType } from "@/types";

interface SearchAddButtonProps {
  comic: SearchResult;
  contentType: ContentType;
  /** Extra classes for layout, e.g. a full-width button on a grid card. */
  className?: string;
  /** Hides the "In library" text where the row is too narrow for it. */
  inLibraryClass?: string;
}

/** What people do on the page when they are not waiting for the series they added. */
const MOVED_ON_EVENTS = [
  "pointerdown",
  "pointermove",
  "keydown",
  "wheel",
  "touchmove",
];

export default function SearchAddButton({
  comic,
  contentType,
  className = "",
  inLibraryClass = "inline-flex",
}: SearchAddButtonProps) {
  const resultId = comic.comicid ?? comic.id;
  const running = useSeriesAdd(resultId);
  const addComicMutation = useAddComic();
  const addMangaMutation = useAddManga();
  const { addToast } = useToast();
  const [folderOpen, setFolderOpen] = useState(false);
  const [folder, setFolder] = useState("");
  const [folderError, setFolderError] = useState<string | null>(null);

  // The button gives way to a link while the page stays: keep the keyboard here.
  const buttonRef = useRef<HTMLButtonElement>(null);
  const linkRef = useRef<HTMLAnchorElement>(null);
  const formRef = useRef<HTMLFormElement>(null);
  const focusedRef = useRef(false);

  const isManga = contentType === "manga";

  const navigate = useNavigate();
  const resultRef = useRef<Element | null>(null);
  // From Add until the series opens, the add fails or the user goes on.
  const isWaitingRef = useRef(false);
  const isRunning = running?.state === "adding";
  // A guessed failure may still turn out well, see `recheckSeriesAdds`.
  const isUndecided = isRunning || !!running?.isGuess;

  useEffect(() => {
    if (!isUndecided) return;

    const noteMovedOn = (event: Event) => {
      if (!isWaitingRef.current) return;
      const target = event.target as Element;
      if (event.type === "pointermove") {
        // The folder dialog leaves the pointer on any result: that one counts
        // as the own one.
        resultRef.current ??= target.closest("[data-search-result]");
        if (!resultRef.current || resultRef.current.contains(target)) return;
      }
      // The second half of a double click.
      if (event.type === "pointerdown" && buttonRef.current?.contains(target)) {
        return;
      }
      // Trying again after a guessed failure is a new start.
      if (!isRunning) isWaitingRef.current = false;
      else moveOn();
    };

    const options = { capture: true, passive: true };
    for (const type of MOVED_ON_EVENTS) {
      window.addEventListener(type, noteMovedOn, options);
    }
    return () => {
      for (const type of MOVED_ON_EVENTS) {
        window.removeEventListener(type, noteMovedOn, options);
      }
    };
  }, [isUndecided, isRunning]);

  // Open the series for someone who waits for it. Others get a link.
  const openableId =
    running?.state === "added" || (isRunning && running.hasPage)
      ? running.libraryId
      : null;
  useEffect(() => {
    if (!isWaitingRef.current || (!openableId && isUndecided)) return;
    isWaitingRef.current = false;
    if (openableId && mayOpenSeries()) navigate(`/library/${openableId}`);
  }, [openableId, isUndecided, navigate]);

  const add = async (folder?: string) => {
    const attempt = startSeriesAdd(resultId, comic.name);
    isWaitingRef.current = true;
    let response: { comicid?: string };
    try {
      const input = folder ? { id: resultId, folder } : resultId;
      response = (
        isManga
          ? await addMangaMutation.mutateAsync(input)
          : await addComicMutation.mutateAsync(input)
      ) as typeof response;
    } catch (err) {
      if (refuseSeriesAdd(resultId, attempt)) throw err;
      return;
    }
    const accepted = acceptSeriesAdd(
      resultId,
      attempt,
      response?.comicid ?? resultId,
    );
    // Forgotten: it failed, or was deleted, before the answer. Or it was added
    // again.
    if (!accepted) return;
    if (accepted.state === "failed") {
      // Its failure was reported first; under its own ID it is shown already.
      if (accepted.libraryId === resultId || accepted.isTold) return;
      throw new Error(t`Couldn't add ${ph({ label: accepted.name })}`);
    }
    addToast({
      type: "success",
      title: isManga ? t`Adding manga...` : t`Adding comic...`,
      description: folder
        ? t`${ph({ name: comic.name })} is being added to ${folder}. Please wait...`
        : t`${ph({ name: comic.name })} is being added to your library. Please wait...`,
      duration: 5000,
    });
  };

  const showFailure = (err: unknown) => {
    addToast({
      type: "error",
      title: isManga ? t`Failed to Add Manga` : t`Failed to Add Comic`,
      description: err instanceof Error ? err.message : t`Unknown error`,
    });
  };

  const handleAdd = async (e: React.MouseEvent<HTMLButtonElement>) => {
    e.stopPropagation();
    resultRef.current = e.currentTarget.closest("[data-search-result]");
    try {
      await add();
    } catch (err) {
      showFailure(err);
    }
  };

  const handleFolderAdd = async () => {
    resultRef.current = null;
    setFolderError(null);
    try {
      await add(folder.trim());
      setFolderOpen(false);
    } catch (err) {
      // The user may have closed the dialog, or left the page, meanwhile.
      if (!formRef.current) showFailure(err);
      setFolderError(err instanceof Error ? err.message : t`Unknown error`);
    }
  };

  const isPending = isManga
    ? addMangaMutation.isPending
    : addComicMutation.isPending;

  const folderDialog = (
    <Dialog open={folderOpen} onOpenChange={setFolderOpen}>
      <DialogContent
        className="max-w-md"
        finalFocus={() => linkRef.current ?? buttonRef.current}
        onClick={(e) => e.stopPropagation()}
      >
        <DialogHeader>
          <DialogTitle>
            {t`Add ${ph({ name: comic.name })} to a folder`}
          </DialogTitle>
          <DialogDescription>
            <Trans>
              Choose a folder on the server, inside one of your library roots.
              Leave it empty to use the automatic folder.
            </Trans>
          </DialogDescription>
        </DialogHeader>
        <form
          ref={formRef}
          className="grid gap-4"
          onSubmit={(e) => {
            e.preventDefault();
            void handleFolderAdd();
          }}
        >
          <div className="grid gap-1.5">
            <Label htmlFor={`add-folder-${comic.comicid ?? comic.id}`}>
              <Trans>Folder</Trans>
            </Label>
            <Input
              id={`add-folder-${comic.comicid ?? comic.id}`}
              value={folder}
              onChange={(e) => setFolder(e.target.value)}
              placeholder="/comics/Magazines/Wizard"
              className="font-mono"
              autoComplete="off"
              spellCheck={false}
            />
            <p className="text-xs text-muted-foreground">
              <Trans>
                Use the path Comicarr sees. In Docker, that is the path inside
                the container. Extra roots are listed under Settings, Folders
                and naming.
              </Trans>
            </p>
          </div>
          {folderError ? (
            <p role="alert" className="text-sm text-status-error">
              {folderError}
            </p>
          ) : null}
          <DialogFooter>
            <Button
              type="button"
              variant="outline"
              onClick={() => setFolderOpen(false)}
            >
              <Trans>Cancel</Trans>
            </Button>
            <Button type="submit" disabled={isPending}>
              {isManga ? t`Add manga` : t`Add comic`}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );

  const baseClass = `inline-flex min-h-8 items-center justify-center gap-1.5 rounded-control border border-border-strong bg-surface-1 px-3 text-[13px] font-medium transition-colors ${className}`;

  // A manga match is stored under its library ID, not the provider's.
  const libraryId = running
    ? running.state === "added" && running.libraryId
    : comic.in_library &&
      ((typeof comic.haveit === "object" && comic.haveit?.comicid) || resultId);

  const inLibrary = !!libraryId;
  useEffect(() => {
    if (inLibrary && focusedRef.current) {
      linkRef.current?.focus({ preventScroll: true });
    }
  }, [inLibrary]);

  if (libraryId) {
    return (
      <div
        className={`flex min-h-8 flex-wrap items-center justify-end gap-x-3 ${className}`}
      >
        <span
          className={`${inLibraryClass} min-w-0 items-center gap-1.5 text-[13px] text-foreground`}
        >
          <Trans>
            <StatusDot tone="active" />
            In library
          </Trans>
        </span>
        <Link
          ref={linkRef}
          to={`/library/${libraryId}`}
          aria-label={t`Open ${ph({ name: comic.name })}`}
          className="inline-flex items-center gap-0.5 text-[13px] font-medium text-foreground hover:text-foreground-2"
        >
          <Trans>Open</Trans>
          <ChevronRight className="size-3.5 text-muted-foreground" />
        </Link>
      </div>
    );
  }

  return (
    <div className={`inline-flex gap-1 ${className}`}>
      <button
        ref={buttonRef}
        type="button"
        onClick={isRunning ? undefined : handleAdd}
        onFocus={() => {
          focusedRef.current = true;
        }}
        onBlur={() => {
          focusedRef.current = false;
        }}
        // Not `disabled`, which would drop the keyboard focus.
        aria-disabled={isRunning}
        aria-label={
          isRunning
            ? t`Adding ${ph({ name: comic.name })}`
            : t`Add ${ph({ name: comic.name })}`
        }
        className={`${baseClass} flex-1 ${
          isRunning
            ? "cursor-default text-muted-foreground"
            : "text-foreground hover:border-border-emphasis hover:bg-surface-2"
        }`}
      >
        {isRunning ? (
          <Loader2 className="size-3.5 shrink-0 animate-spin" />
        ) : (
          <Plus className="size-3.5" />
        )}
        {isRunning ? t`Adding…` : t`Add`}
      </button>
      {!isRunning && (
        <button
          type="button"
          onClick={(e) => {
            e.stopPropagation();
            setFolderError(null);
            setFolderOpen(true);
          }}
          aria-label={t`Add ${ph({ name: comic.name })} to a chosen folder`}
          title={t`Add to a chosen folder`}
          className="inline-flex h-8 w-8 items-center justify-center rounded-control border border-border-subtle text-muted-foreground transition-colors hover:border-border-strong hover:text-foreground"
        >
          <FolderPlus className="size-3.5" aria-hidden="true" />
        </button>
      )}
      {folderDialog}
    </div>
  );
}
