import { ph, plural, t } from "@lingui/core/macro";
import { Trans } from "@lingui/react/macro";
import { useState, useEffect } from "react";
import { Check, X } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import ConfidenceBadge from "@/components/import/ConfidenceBadge";
import type { ScanResult } from "@/types";

interface LibraryScanResultsProps {
  results: ScanResult[];
  scanId: string;
  onConfirm: (
    scanId: string,
    selectedIds: string[],
    chosenFolders: Record<string, string>,
  ) => void;
  isConfirming: boolean;
  type: "comic" | "manga";
}

/** "Reconciled 3 existing manga series." / "3 existing comic series reconciled". */
function reconciledLine(
  type: "comic" | "manga",
  count: number,
  sentence: boolean,
): string {
  if (type === "manga") {
    return sentence
      ? plural(count, {
          one: "Reconciled # existing manga series.",
          other: "Reconciled # existing manga series.",
        })
      : plural(count, {
          one: "# existing manga series reconciled",
          other: "# existing manga series reconciled",
        });
  }
  return sentence
    ? plural(count, {
        one: "Reconciled # existing comic series.",
        other: "Reconciled # existing comic series.",
      })
    : plural(count, {
        one: "# existing comic series reconciled",
        other: "# existing comic series reconciled",
      });
}

/** Two folders can have one name, below two publishers. */
function folderKey(result: ScanResult): string {
  return result.folder ?? result.series_name;
}

/** The series of these folders. Two folders can have one series. */
function idsOf(results: ScanResult[]): string[] {
  return [...new Set(results.map((r) => r.match!.comicid))];
}

export default function LibraryScanResults({
  results: scanResults,
  scanId,
  onConfirm,
  isConfirming,
  type,
}: LibraryScanResultsProps) {
  // The comicid that the person chose for a folder instead of the match.
  const [chosen, setChosen] = useState<Record<string, string>>({});
  const results = scanResults.map((result) => {
    const choice = result.choices?.find(
      (c) => c.comicid === chosen[folderKey(result)],
    );
    return choice && result.match
      ? { ...result, match: { ...result.match, ...choice } }
      : result;
  });
  const matchedResults = results.filter(
    (r) => r.matched && r.match?.comicid && !r.already_in_library,
  );
  const reconciledResults = results.filter((r) => r.reconciled);
  // A match that may be another series of the same name waits for the person.
  const certainIds = idsOf(matchedResults.filter((r) => !r.match!.unsure));
  const [selectedIds, setSelectedIds] = useState<string[]>(certainIds);

  useEffect(() => {
    // eslint-disable-next-line react-hooks/set-state-in-effect -- Reset selection when server scan results change
    setSelectedIds(certainIds);
    setChosen({});
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [scanResults]);

  const choose = (result: ScanResult, comicId: string) => {
    // Another folder can have the same match, and keeps it.
    const previous = results.some(
      (r) => r !== result && r.match?.comicid === result.match?.comicid,
    )
      ? undefined
      : result.match?.comicid;
    setChosen((prev) => ({ ...prev, [folderKey(result)]: comicId }));
    setSelectedIds((prev) => [
      ...prev.filter((id) => id !== previous && id !== comicId),
      comicId,
    ]);
  };

  const confirm = () => {
    const chosenFolders = Object.fromEntries(
      results
        .filter((r) => chosen[folderKey(r)] && r.match)
        .filter((r) => selectedIds.includes(r.match!.comicid))
        .map((r) => [r.match!.comicid, r.folder ?? ""]),
    );
    onConfirm(scanId, selectedIds, chosenFolders);
  };

  const toggleSelection = (comicId: string) => {
    setSelectedIds((prev) =>
      prev.includes(comicId)
        ? prev.filter((id) => id !== comicId)
        : [...prev, comicId],
    );
  };

  const selectAll = () => {
    setSelectedIds(idsOf(matchedResults));
  };

  // "Select All" takes the guesses too.
  const isGuess = (r: ScanResult) => r.match!.unsure && !chosen[folderKey(r)];
  const settledIds = idsOf(matchedResults.filter((r) => !isGuess(r)));
  const guesses = idsOf(matchedResults.filter(isGuess)).filter(
    (id) => selectedIds.includes(id) && !settledIds.includes(id),
  ).length;

  const deselectAll = () => {
    setSelectedIds([]);
  };

  // Those that need a decision first, those without a match last.
  const rank = (result: ScanResult) =>
    !result.matched || !result.match?.comicid ? 2 : result.match.unsure ? 0 : 1;

  const importableResults = results
    .filter((r) => !r.already_in_library)
    .sort((left, right) => {
      if (rank(left) !== rank(right)) {
        return rank(left) - rank(right);
      }

      return left.series_name.localeCompare(right.series_name, undefined, {
        numeric: true,
        sensitivity: "base",
      });
    });

  if (importableResults.length === 0) {
    return (
      <div className="rounded-lg border border-border bg-muted/50 p-6 text-center text-muted-foreground">
        <Trans>
          No new series found in directory. All series are already in your
          library.
        </Trans>
        {reconciledResults.length > 0 && (
          <span className="block mt-1 text-foreground">
            {reconciledLine(type, reconciledResults.length, true)}
          </span>
        )}
      </div>
    );
  }

  return (
    <div className="rounded-lg border border-border bg-card">
      <div className="flex items-center justify-between border-b border-border px-4 py-3">
        <div className="text-sm text-muted-foreground">
          {t`${ph({ matched: matchedResults.length })} matched of ${ph({ found: importableResults.length })} series found`}
          {reconciledResults.length > 0 && (
            <span className="ms-2">
              {reconciledLine(type, reconciledResults.length, false)}
            </span>
          )}
          {selectedIds.length > 0 && (
            <span className="ms-2 font-medium text-foreground">
              {t`(${ph({ count: selectedIds.length })} selected)`}
            </span>
          )}
          {guesses > 0 && (
            <span className="ms-2 font-medium text-foreground">
              {plural(guesses, {
                one: "# of them is a guess. Check its year first.",
                other: "# of them are guesses. Check their years first.",
              })}
            </span>
          )}
        </div>
        <div className="flex items-center gap-2">
          <Button variant="ghost" size="sm" onClick={selectAll}>
            <Trans>Select All</Trans>
          </Button>
          <Button variant="ghost" size="sm" onClick={deselectAll}>
            <Trans>Deselect All</Trans>
          </Button>
          <Button
            size="sm"
            onClick={confirm}
            disabled={selectedIds.length === 0 || isConfirming}
          >
            <Check className="w-4 h-4 me-1" />
            {t`Import Selected (${ph({ count: selectedIds.length })})`}
          </Button>
        </div>
      </div>

      <div className="divide-y divide-border">
        {importableResults.map((result) => {
          const comicId = result.match?.comicid;
          const isSelected = comicId ? selectedIds.includes(comicId) : false;
          const isSelectable = result.matched && !!comicId;
          const isShared =
            isSelected &&
            matchedResults.filter((r) => r.match!.comicid === comicId).length >
              1;

          return (
            <div
              key={folderKey(result)}
              className={`flex items-center gap-3 px-4 py-3 ${
                isSelectable ? "hover:bg-muted/50 cursor-pointer" : "opacity-60"
              }`}
              onClick={() =>
                isSelectable && comicId && toggleSelection(comicId)
              }
            >
              <Checkbox
                aria-label={t`Select ${ph({ series_name: result.series_name })}`}
                checked={isSelected}
                disabled={!isSelectable}
                onClick={(event) => event.stopPropagation()}
                onCheckedChange={() =>
                  isSelectable && comicId && toggleSelection(comicId)
                }
              />

              <div className="flex-1 min-w-0">
                <div className="flex items-center gap-2">
                  <span className="font-medium truncate">
                    {result.series_name}
                  </span>
                  <span className="text-xs text-muted-foreground">
                    {plural(result.file_count, {
                      one: "(# file)",
                      other: "(# files)",
                    })}
                  </span>
                </div>
                {result.match && (
                  <div className="text-sm text-muted-foreground flex items-center gap-2 mt-0.5">
                    <span className="truncate">
                      {result.match.name}
                      {result.match.year && ` (${result.match.year})`}
                    </span>
                    {type === "comic" && result.match.publisher && (
                      <span className="text-xs">{result.match.publisher}</span>
                    )}
                    {type === "manga" && result.match.source && (
                      <span className="text-xs uppercase">
                        {result.match.source}
                      </span>
                    )}
                  </div>
                )}
                {result.match?.unsure && (
                  <div className="text-sm text-muted-foreground mt-0.5">
                    <Trans>
                      Not certain. Select it if this is the right series.
                    </Trans>
                    {result.choices && (
                      <select
                        aria-label={t`Series for ${ph({ series_name: result.series_name })}`}
                        className="mt-1 block h-8 max-w-full rounded-control border border-border-strong bg-surface-2 px-2 text-foreground"
                        value={comicId}
                        onClick={(event) => event.stopPropagation()}
                        onChange={(event) => choose(result, event.target.value)}
                      >
                        {result.choices.map((choice) => (
                          <option key={choice.comicid} value={choice.comicid}>
                            {[
                              choice.year
                                ? `${choice.name} (${choice.year})`
                                : choice.name,
                              choice.publisher,
                              plural(Number(choice.issues) || 0, {
                                one: "# issue",
                                other: "# issues",
                              }),
                            ]
                              .filter(Boolean)
                              .join(" · ")}
                          </option>
                        ))}
                      </select>
                    )}
                  </div>
                )}
                {isShared && (
                  <div className="text-sm text-foreground mt-0.5">
                    <Trans>
                      More than one folder is set to this series. Only one of
                      them will be used.
                    </Trans>
                  </div>
                )}
                {result.error && (
                  <div className="text-sm text-destructive flex items-center gap-1 mt-0.5">
                    <X className="w-3 h-3" />
                    {result.error_code === "comicvine_refused"
                      ? t`Comic Vine allows no more requests for now. Import the series that matched, then scan again in an hour.`
                      : result.error}
                  </div>
                )}
              </div>

              {result.match ? (
                <ConfidenceBadge confidence={result.match.confidence} />
              ) : (
                <span className="text-xs text-muted-foreground">
                  {result.error ? t`Not checked` : t`No match`}
                </span>
              )}
            </div>
          );
        })}
      </div>
    </div>
  );
}
