import { ph, plural, t } from "@lingui/core/macro";
import { Trans } from "@lingui/react/macro";
import { Link } from "react-router-dom";
import { Button } from "@/components/ui/button";
import { Callout } from "@/components/ui/callout";
import { useToast } from "@/components/ui/toast";
import { useLibraryImport, useLibraryImportAction } from "@/hooks/useImport";
import { errorText } from "@/lib/api";

function failureReason(reason: string | null): string {
  switch (reason) {
    case "metadata_fetch_failed":
      return t`The metadata provider did not return this series.`;
    case "recovery_attempts_exhausted":
      return t`Comicarr stopped several times while adding this series.`;
    case "add_unfinished":
    case null:
      return t`The add did not finish. See the server log for details.`;
    default:
      return reason;
  }
}

/** How the background import is going, and which series it could not add. */
export default function LibraryImportStatus() {
  const { data } = useLibraryImport();
  const stop = useLibraryImportAction("stop");
  const retry = useLibraryImportAction("retry");
  const { addToast } = useToast();
  if (!data) return null;

  const { waiting, added, stopped, failed, failures } = data;
  if (!waiting && !added && !stopped && !failed) return null;

  const counts = [
    added && plural(added, { one: "# series added", other: "# series added" }),
    stopped &&
      plural(stopped, { one: "# series stopped", other: "# series stopped" }),
    failed &&
      plural(failed, {
        one: "# series could not be added",
        other: "# series could not be added",
      }),
  ].filter(Boolean);
  const onError = (error: Error) =>
    addToast({
      type: "error",
      message: t`Could not change the import: ${ph({ error: errorText(error) })}`,
    });

  return (
    <Callout
      tone={failed ? "warning" : waiting ? "info" : "success"}
      role="status"
      // The counts change with every series; announce only the end.
      aria-live={waiting ? "off" : "polite"}
      className="space-y-2 px-3.5 py-3 text-[12px]"
    >
      <div className="flex items-start gap-3">
        <div className="min-w-0 flex-1">
          <p className="font-medium">
            {waiting
              ? plural(waiting, {
                  one: "Importing in the background, # series left. You can leave this page.",
                  other:
                    "Importing in the background, # series left. You can leave this page.",
                })
              : t`Import finished`}
          </p>
          <p>{counts.join(" · ")}</p>
        </div>
        {waiting > 0 && (
          <Button
            type="button"
            variant="outline"
            size="compact"
            disabled={stop.isPending}
            onClick={() => stop.mutate(undefined, { onError })}
          >
            <Trans>Stop import</Trans>
          </Button>
        )}
        {failed > 0 && (
          <Button
            type="button"
            variant="outline"
            size="compact"
            disabled={retry.isPending}
            onClick={() => retry.mutate(undefined, { onError })}
          >
            <Trans>Retry failed</Trans>
          </Button>
        )}
      </div>
      {failures.length > 0 && (
        <ul className="max-h-60 space-y-1 overflow-auto">
          {failures.map((failure) => (
            <li key={failure.comicid} className="line-clamp-3 break-words">
              <span className="font-medium">
                {failure.name || failure.comicid}
              </span>{" "}
              {failureReason(failure.reason)}
            </li>
          ))}
        </ul>
      )}
      <Link
        to="/activity"
        className="inline-block underline underline-offset-2"
      >
        <Trans>See each series in Activity</Trans>
      </Link>
    </Callout>
  );
}
