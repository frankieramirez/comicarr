import { ph, t } from "@lingui/core/macro";
import { ArrowDown, ArrowUp } from "lucide-react";
import { Button } from "@/components/ui/button";

const MIRRORS = ["mega", "mediafire", "pixeldrain", "main"] as const;
type Mirror = (typeof MIRRORS)[number];

const MIRROR_LABEL = (): Record<Mirror, string> => ({
  mega: t`Mega`,
  mediafire: t`MediaFire`,
  pixeldrain: t`Pixeldrain`,
  main: t`GetComics server`,
});

function isMirror(name: string): name is Mirror {
  return (MIRRORS as readonly string[]).includes(name);
}

/** The stored order as shown: known mirrors in stored order, then any missing ones. */
function rowsOf(value: string | undefined): Mirror[] {
  const stored = (value ?? "")
    .split(",")
    .map((part) => part.trim().toLowerCase())
    .filter(isMirror);
  const known = [...new Set(stored)];
  return [...known, ...MIRRORS.filter((mirror) => !known.includes(mirror))];
}

/** True when the stored value already names each mirror once, exactly. */
function isComplete(value: string): boolean {
  const parts = value.split(",").map((part) => part.trim());
  return (
    parts.length === MIRRORS.length &&
    MIRRORS.every(
      (mirror) => parts.filter((part) => part === mirror).length === 1,
    )
  );
}

function move(items: Mirror[], from: number, to: number): Mirror[] {
  const next = [...items];
  const [item] = next.splice(from, 1);
  next.splice(to, 0, item);
  return next;
}

export function DdlMirrorOrder({
  value,
  onChange,
}: {
  value: string | undefined;
  onChange: (next: string) => void;
}) {
  const rows = rowsOf(value);
  const labels = MIRROR_LABEL();
  const reorder = (from: number, to: number) =>
    onChange(move(rows, from, to).join(", "));

  return (
    <div className="grid gap-2">
      <div className="text-[13px] font-medium">{t`Mirror order`}</div>
      <p className="text-xs text-muted-foreground">
        {t`When a GetComics post offers several download links, Comicarr tries them in this order.`}
      </p>
      {value !== undefined && !isComplete(value) && (
        <p className="text-xs text-muted-foreground">
          {t`The saved order doesn't list each mirror exactly once. Move a mirror and save to store the order shown.`}
        </p>
      )}
      <ol aria-label={t`Mirror order`} className="divide-y rounded-lg border">
        {rows.map((mirror, index) => (
          <li key={mirror} className="flex items-center gap-3 px-3 py-2">
            <span className="mono-meta w-5 text-end text-muted-foreground">
              {index + 1}
            </span>
            <span className="min-w-0 flex-1 truncate text-[13px]">
              {labels[mirror]}
            </span>
            <Button
              type="button"
              variant="ghost"
              size="icon-sm"
              aria-label={t`Move ${ph({ provider: labels[mirror] })} up`}
              disabled={index === 0}
              onClick={() => reorder(index, index - 1)}
            >
              <ArrowUp aria-hidden="true" />
            </Button>
            <Button
              type="button"
              variant="ghost"
              size="icon-sm"
              aria-label={t`Move ${ph({ provider: labels[mirror] })} down`}
              disabled={index === rows.length - 1}
              onClick={() => reorder(index, index + 1)}
            >
              <ArrowDown aria-hidden="true" />
            </Button>
          </li>
        ))}
      </ol>
    </div>
  );
}
