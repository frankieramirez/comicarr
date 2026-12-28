import { ph, t } from "@lingui/core/macro";
import { Trans } from "@lingui/react/macro";
import { useState, useEffect, useRef } from "react";
import { useNavigate } from "react-router-dom";
import { Plus, Check, FolderPlus, Loader2 } from "lucide-react";
import { useAddComic, useAddManga } from "@/hooks/useSearch";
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
import type { ComicAddedDetail, SearchResult, ContentType } from "@/types";

interface SearchAddButtonProps {
  comic: SearchResult;
  contentType: ContentType;
  /** Extra classes for layout, e.g. a full-width button on a grid card. */
  className?: string;
}

/** What people do on the page when they are not waiting for the series they added. */
const MOVED_ON_EVENTS = [
  "pointerdown",
  "pointermove",
  "keydown",
  "wheel",
  "touchmove",
];

/** The card is gone once the series page opens, so the rest of the add is followed from here. */
function reportLateFailure(
  comicId: string,
  report: (detail: ComicAddedDetail) => void,
) {
  const follow = (event: Event) => {
    const detail: ComicAddedDetail = JSON.parse(
      (event as CustomEvent<string>).detail,
    );
    if (detail.comicid !== comicId || detail.status === "started") return;
    window.removeEventListener("comic-added", follow);
    if (detail.status === "failure") report(detail);
  };
  window.addEventListener("comic-added", follow);
}

export default function SearchAddButton({
  comic,
  contentType,
  className = "",
}: SearchAddButtonProps) {
  const [isAdded, setIsAdded] = useState(comic.in_library ?? false);
  const [isProcessing, setIsProcessing] = useState(false);
  const addComicMutation = useAddComic();
  const addMangaMutation = useAddManga();
  const { addToast } = useToast();
  const navigate = useNavigate();
  const comicIdRef = useRef<string | null>(null);
  const resultRef = useRef<Element | null>(null);
  const movedOnRef = useRef(false);
  const [folderOpen, setFolderOpen] = useState(false);
  const [folder, setFolder] = useState("");
  const [folderError, setFolderError] = useState<string | null>(null);

  const isManga = contentType === "manga";

  useEffect(() => {
    if (!isProcessing) return;

    const noteMovedOn = (event: Event) => {
      const stayedOnResult =
        event.type === "pointermove" &&
        resultRef.current?.contains(event.target as Node);
      if (!stayedOnResult) movedOnRef.current = true;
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
  }, [isProcessing]);

  useEffect(() => {
    if (!isProcessing || !comicIdRef.current) return;

    const reportFailure = (data: ComicAddedDetail) =>
      addToast({
        type: "error",
        title: t`Failed to Add Series`,
        description:
          data.message || t`An error occurred while adding the series.`,
      });

    const handleAddById = (event: CustomEvent<string>) => {
      try {
        const data: ComicAddedDetail = JSON.parse(event.detail);
        if (data.comicid === comicIdRef.current) {
          // Someone picking the next result keeps the list until the add ends.
          if (data.status === "started" && movedOnRef.current) return;
          if (data.status !== "failure") {
            if (data.status === "started") {
              reportLateFailure(data.comicid, reportFailure);
            }
            navigate(`/library/${comicIdRef.current}`);
            setIsProcessing(false);
            comicIdRef.current = null;
          } else {
            reportFailure(data);
            setIsProcessing(false);
            setIsAdded(false);
            comicIdRef.current = null;
          }
        }
      } catch (error) {
        console.error("Error parsing comic-added event:", error);
      }
    };

    window.addEventListener("comic-added", handleAddById as EventListener);
    return () => {
      window.removeEventListener("comic-added", handleAddById as EventListener);
    };
  }, [isProcessing, navigate, addToast]);

  const add = async (folder?: string) => {
    const id = comic.comicid ?? comic.id;
    comicIdRef.current = id ?? null;
    movedOnRef.current = false;
    setIsProcessing(true);
    try {
      const input = folder ? { id, folder } : id;
      const response = (
        isManga
          ? await addMangaMutation.mutateAsync(input)
          : await addComicMutation.mutateAsync(input)
      ) as {
        comicid?: string;
      };
      if (response?.comicid) {
        comicIdRef.current = response.comicid;
      }
      setIsAdded(true);
      addToast({
        type: "success",
        title: isManga ? t`Adding manga...` : t`Adding comic...`,
        description: folder
          ? t`${ph({ name: comic.name })} is being added to ${folder}. Please wait...`
          : t`${ph({ name: comic.name })} is being added to your library. Please wait...`,
        duration: 5000,
      });
    } catch (err) {
      setIsProcessing(false);
      setIsAdded(false);
      comicIdRef.current = null;
      throw err;
    }
  };

  const handleAdd = async (e: React.MouseEvent<HTMLButtonElement>) => {
    e.stopPropagation();
    resultRef.current = e.currentTarget.closest("[data-search-result]");
    try {
      await add();
    } catch (err) {
      addToast({
        type: "error",
        title: isManga ? t`Failed to Add Manga` : t`Failed to Add Comic`,
        description: err instanceof Error ? err.message : t`Unknown error`,
      });
    }
  };

  const handleFolderAdd = async () => {
    setFolderError(null);
    try {
      await add(folder.trim());
      setFolderOpen(false);
    } catch (err) {
      setFolderError(err instanceof Error ? err.message : t`Unknown error`);
    }
  };

  const baseClass = `inline-flex h-8 items-center justify-center gap-1.5 rounded-control border border-border-strong bg-surface-1 px-3 text-[13px] font-medium transition-colors ${className}`;

  if (isAdded) {
    return (
      <button
        type="button"
        disabled
        aria-label={t`${ph({ name: comic.name })} added`}
        className={`${baseClass} text-foreground-2`}
      >
        <Check className="size-3.5 text-status-active" />
        <Trans>Added</Trans>
      </button>
    );
  }

  if (isProcessing) {
    return (
      <button
        type="button"
        disabled
        aria-label={t`Adding ${ph({ name: comic.name })}`}
        className={`${baseClass} text-muted-foreground`}
      >
        <Loader2 className="size-3.5 animate-spin" />
        <Trans>Adding…</Trans>
      </button>
    );
  }

  const isPending = isManga
    ? addMangaMutation.isPending
    : addComicMutation.isPending;

  return (
    <div className={`inline-flex gap-1 ${className}`}>
      <button
        type="button"
        onClick={handleAdd}
        disabled={isPending}
        aria-label={t`Add ${ph({ name: comic.name })}`}
        className={`${baseClass} flex-1 text-foreground hover:border-border-emphasis hover:bg-surface-2`}
      >
        <Plus className="size-3.5" />
        {isPending ? t`Adding…` : t`Add`}
      </button>
      <button
        type="button"
        onClick={(e) => {
          e.stopPropagation();
          setFolderError(null);
          setFolderOpen(true);
        }}
        disabled={isPending}
        aria-label={t`Add ${ph({ name: comic.name })} to a chosen folder`}
        title={t`Add to a chosen folder`}
        className="inline-flex h-8 w-8 items-center justify-center rounded-control border border-border-subtle text-muted-foreground transition-colors hover:border-border-strong hover:text-foreground"
      >
        <FolderPlus className="size-3.5" aria-hidden="true" />
      </button>

      <Dialog open={folderOpen} onOpenChange={setFolderOpen}>
        <DialogContent
          className="max-w-md"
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
    </div>
  );
}
