import { plural, t } from "@lingui/core/macro";
import { Trans } from "@lingui/react/macro";
import { useState } from "react";
import { Link } from "react-router-dom";
import { ImageOff } from "lucide-react";
import { SectionHeader } from "@/components/ui/section-header";
import {
  PanelBody,
  PanelSkeleton,
} from "@/components/dashboard/DashboardPanel";
import { useSeries } from "@/hooks/useSeries";
import { panelState } from "@/lib/panelState";
import { coverCardImage } from "@/lib/series-utils";
import type { Comic } from "@/types";
import { formatNumber } from "@/lib/intl";

/**
 * The two library sections of the v2 dashboard's main column: the newest
 * series as covers, and the series with the most wanted issues.
 *
 * Both derive from the same `GET /api/series` read the Library page uses, so
 * they share its cache and can never disagree with it.
 */

const RECENT_COUNT = 6;
const WANTED_COUNT = 3;

function count(value: unknown): number {
  return parseInt(String(value ?? 0), 10) || 0;
}

function Cover({ comic }: { comic: Comic }) {
  const [failed, setFailed] = useState(false);
  const cover = coverCardImage(comic.ComicID);
  return (
    <div className="aspect-[2/3] overflow-hidden rounded-md bg-surface-2">
      {cover && !failed ? (
        <img
          {...cover}
          alt=""
          loading="lazy"
          onError={() => setFailed(true)}
          className="size-full object-cover transition-transform duration-200 group-hover:scale-[1.03]"
        />
      ) : (
        <div className="flex size-full items-center justify-center text-muted-foreground">
          <ImageOff className="size-6" />
        </div>
      )}
    </div>
  );
}

export function RecentlyAdded() {
  const series = useSeries();
  const recent = [...(series.data ?? [])]
    .filter((comic) => comic.DateAdded)
    .sort((a, b) => String(b.DateAdded).localeCompare(String(a.DateAdded)))
    .slice(0, RECENT_COUNT);
  const state = panelState(series, recent.length === 0);

  return (
    <section data-testid="recently-added">
      <SectionHeader
        title={t`Recently added`}
        action={{ label: t`Open library`, to: "/library" }}
      />
      <PanelBody
        state={state}
        label={t`Recently added`}
        skeleton={<PanelSkeleton rows={1} rowHeight={180} />}
        empty={t`No series yet. Add one from the search box.`}
        onRetry={() => void series.refetch()}
        isRetrying={series.isFetching}
      >
        {() => (
          <div className="grid grid-cols-3 gap-4 sm:grid-cols-6">
            {recent.map((comic) => (
              <Link
                key={comic.ComicID}
                to={`/library/${comic.ComicID}`}
                className="group min-w-0"
              >
                <Cover comic={comic} />
                <div className="mt-2 truncate text-[13px] text-foreground">
                  {comic.ComicName}
                </div>
                <div className="mono-meta">
                  {count(comic.Have)} / {count(comic.Total)}
                </div>
              </Link>
            ))}
          </div>
        )}
      </PanelBody>
    </section>
  );
}

export function MostWanted() {
  const series = useSeries();
  // The Wanted page's count, per series: a Skipped issue is not wanted.
  const ranked = (series.data ?? [])
    .map((comic) => ({ comic, wanted: count(comic.Wanted) }))
    .filter(({ wanted }) => wanted > 0)
    .sort((a, b) => b.wanted - a.wanted);
  const top = ranked.slice(0, WANTED_COUNT);
  const totalWanted = ranked.reduce((sum, row) => sum + row.wanted, 0);
  const state = panelState(series, top.length === 0);

  return (
    <section data-testid="most-wanted">
      <SectionHeader
        title={t`Most wanted`}
        meta={
          state === "content"
            ? plural(ranked.length, {
                one: `${formatNumber(totalWanted)} wanted across # series`,
                other: `${formatNumber(totalWanted)} wanted across # series`,
              })
            : undefined
        }
        action={{ label: t`Open Wanted`, to: "/wanted" }}
      />
      <PanelBody
        state={state}
        label={t`Most wanted`}
        skeleton={<PanelSkeleton rows={3} rowHeight={36} />}
        empty={
          (series.data?.length ?? 0) === 0
            ? t`Nothing wanted yet. Add a series to start.`
            : t`No issues are wanted right now.`
        }
        onRetry={() => void series.refetch()}
        isRetrying={series.isFetching}
      >
        {() => (
          <div className="border-t border-border-subtle">
            {top.map(({ comic, wanted }) => (
              <Link
                key={comic.ComicID}
                to={`/library/${comic.ComicID}`}
                className="flex h-9 items-center gap-3 border-b border-border-subtle px-2 text-sm hover:bg-surface-1"
              >
                <span className="min-w-0 flex-1 truncate">
                  {comic.ComicName}
                </span>
                <span className="font-mono text-xs text-foreground-2">
                  <Trans>{wanted} wanted</Trans>
                </span>
              </Link>
            ))}
          </div>
        )}
      </PanelBody>
    </section>
  );
}
