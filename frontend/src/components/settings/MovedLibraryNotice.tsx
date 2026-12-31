import { plural } from "@lingui/core/macro";
import { Trans } from "@lingui/react/macro";
import { FolderSync, LoaderCircle } from "lucide-react";
import { useRef } from "react";
import { Button } from "@/components/ui/button";
import { Callout } from "@/components/ui/callout";
import { useToast } from "@/components/ui/toast";
import {
  useFollowMovedLibrary,
  useMovedLibrary,
} from "@/hooks/useMovedLibrary";
import { getErrorMessage } from "@/lib/api";

/**
 * Says that series still use the folders from before the library moved, and
 * changes them on a click. Settings shows every such series and looks at the
 * disk again; the dashboard only speaks up when files are out of reach.
 */
export default function MovedLibraryNotice({
  place,
}: {
  place: "dashboard" | "settings";
}) {
  const { data } = useMovedLibrary(place === "settings");
  const follow = useFollowMovedLibrary();
  const { addToast } = useToast();
  const busy = useRef(false);

  if (!data || data.count === 0) return null;
  if (place === "dashboard" && data.lost === 0) return null;

  const change = () => {
    // A double click comes before the button is off.
    if (busy.current) return;
    busy.current = true;
    follow.mutate(undefined, {
      onSettled: () => {
        busy.current = false;
      },
      onSuccess: ({ changed }) =>
        addToast({
          type: changed > 0 ? "success" : "info",
          message: plural(changed, {
            one: "# series now uses its folder in your library.",
            other: "# series now use their folders in your library.",
          }),
        }),
      onError: (error) =>
        addToast({
          type: "error",
          message: getErrorMessage(error),
        }),
    });
  };

  return (
    <Callout
      tone="warning"
      className="mb-6 flex items-start gap-3"
      data-testid="moved-library"
    >
      <FolderSync aria-hidden="true" className="mt-0.5 size-4 shrink-0" />
      <div className="min-w-0 flex-1 space-y-2 text-sm">
        <p className="font-medium">
          {plural(data.count, {
            one: "# series still uses its old folder, but it is in your library folders too.",
            other:
              "# series still use their old folders, but they are in your library folders too.",
          })}
        </p>
        {data.lost > 0 && (
          <p>
            {plural(data.lost, {
              one: "The files of # series are not in the old folder. Comicarr cannot reach them, and new downloads do not go to your library.",
              other:
                "The files of # series are not in the old folders. Comicarr cannot reach them, and new downloads do not go to your library.",
            })}
          </p>
        )}
        <ul className="space-y-1.5 font-mono text-xs break-all">
          {data.examples.map((example) => (
            <li key={example.old}>
              <span className="text-muted-foreground">{example.old}</span>
              <br />
              {example.new}
            </li>
          ))}
        </ul>
        <p>
          <Trans>
            This changes only where Comicarr looks. No file is moved. If the old
            disk is only away for the moment, wait until it is back.
          </Trans>
        </p>
        {data.left > 0 && (
          <p>
            {plural(data.left, {
              one: "# more series stays as it is. It was not found there, or its old folder has files that are nowhere else.",
              other:
                "# more series stay as they are. They were not found there, or their old folders have files that are nowhere else.",
            })}
          </p>
        )}
        <Button
          type="button"
          size="toolbar"
          onClick={change}
          disabled={follow.isPending}
        >
          {follow.isPending && <LoaderCircle className="animate-spin" />}
          <Trans>Use the folders in my library</Trans>
        </Button>
      </div>
    </Callout>
  );
}
