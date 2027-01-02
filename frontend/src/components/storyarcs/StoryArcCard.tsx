import { plural, t } from "@lingui/core/macro";
import { Link } from "react-router-dom";
import { Image as ImageIcon } from "lucide-react";
import { StatusDot } from "@/components/ui/status-dot";
import { arcImage } from "@/lib/series-utils";
import type { StoryArc } from "@/types";

interface StoryArcCardProps {
  arc: StoryArc;
}

/** One story arc as a Library list row: art, name, held share, status. */
export default function StoryArcCard({ arc }: StoryArcCardProps) {
  const image = arcImage(arc);
  const missing = Math.max(0, arc.Total - arc.Have);
  const complete = arc.Total > 0 && missing === 0;
  const sub = [arc.Publisher, arc.SpanYears].filter(Boolean).join(" · ");

  return (
    <Link
      to={`/story-arcs/${arc.StoryArcID}`}
      className="grid grid-cols-[100px_minmax(0,1fr)] items-center gap-4 border-b border-border-subtle px-2 py-2.5 transition-colors hover:bg-surface-1 md:grid-cols-[100px_minmax(0,1fr)_140px] @[44rem]:grid-cols-[100px_minmax(0,1fr)_220px_140px]"
    >
      <div className="h-[52px] w-[100px] overflow-hidden rounded-md bg-surface-2">
        {image ? (
          <img
            {...image}
            alt={arc.StoryArc}
            loading="lazy"
            className="h-full w-full object-cover"
          />
        ) : (
          <div className="flex h-full items-center justify-center text-muted-foreground">
            <ImageIcon className="size-5" />
          </div>
        )}
      </div>

      <div className="min-w-0">
        <h3 className="truncate text-sm font-medium text-foreground">
          {arc.StoryArc}
        </h3>
        {sub && (
          <p className="mt-0.5 truncate text-[13px] text-foreground-2">{sub}</p>
        )}
      </div>

      {/* The bar leaves first: beside the menu a tablet has no room for it. */}
      <div className="hidden items-center gap-3 @[44rem]:flex">
        <div className="h-1 flex-1 overflow-hidden rounded-full bg-surface-3">
          <div
            className="h-full rounded-full bg-status-downloaded"
            style={{ width: `${Math.min(arc.percent, 100)}%` }}
          />
        </div>
        <span className="shrink-0 font-mono text-xs text-foreground-2">
          {arc.Have} / {arc.Total}
        </span>
      </div>

      <div className="hidden items-center gap-1.5 text-[13px] md:flex">
        <StatusDot tone={complete ? "active" : "muted"} />
        <span className={complete ? "text-foreground" : "text-foreground-2"}>
          {complete
            ? t`Complete`
            : plural(missing, { one: "# missing", other: "# missing" })}
        </span>
      </div>
    </Link>
  );
}
