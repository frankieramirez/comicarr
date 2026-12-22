import type { ReactNode } from "react";
import { Link } from "react-router-dom";
import { ChevronRight } from "lucide-react";
import { cn } from "@/lib/utils";

interface SectionHeaderProps {
  title: string;
  /** A count or timestamp beside the title, in mono. */
  meta?: ReactNode;
  /** One sentence under the title. */
  description?: ReactNode;
  /** The one quiet link out to the full view. */
  action?: { label: string; to: string };
  /** Buttons or a menu, shown before the link. */
  actions?: ReactNode;
  /** `main` sections get a 15px title; `rail` ones a small uppercase label. */
  variant?: "main" | "rail";
  className?: string;
}

/** The heading of a page section. */
export function SectionHeader({
  title,
  meta,
  description,
  action,
  actions,
  variant = "main",
  className,
}: SectionHeaderProps) {
  return (
    <div
      className={cn(
        "mb-2 flex justify-between gap-3",
        description ? "flex-wrap items-start" : "items-center",
        className,
      )}
    >
      <div className="min-w-0">
        <div className="flex min-w-0 items-baseline gap-2.5">
          <h2
            className={cn(
              meta != null && "shrink-0 whitespace-nowrap",
              variant === "rail" &&
                "text-[11px] uppercase tracking-[0.06em] text-muted-foreground",
            )}
          >
            {title}
          </h2>
          {meta != null && (
            <span className="truncate font-mono text-xs text-muted-foreground max-sm:hidden">
              {meta}
            </span>
          )}
        </div>
        {description && (
          <p className="mt-0.5 text-[13px] leading-relaxed text-foreground-2">
            {description}
          </p>
        )}
      </div>
      {(action || actions) && (
        <div className="flex shrink-0 items-center gap-1">
          {actions}
          {action && (
            <Link
              to={action.to}
              className="inline-flex items-center gap-0.5 text-[13px] text-foreground-2 hover:text-foreground"
            >
              {action.label}
              <ChevronRight className="size-3.5 text-muted-foreground" />
            </Link>
          )}
        </div>
      )}
    </div>
  );
}
