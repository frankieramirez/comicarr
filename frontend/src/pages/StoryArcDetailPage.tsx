import { plural, t } from "@lingui/core/macro";
import { useParams } from "react-router-dom";
import { BookMarked } from "lucide-react";
import { SectionHeader } from "@/components/ui/section-header";
import { useStoryArcDetail } from "@/hooks/useStoryArcs";
import {
  RouteError,
  RouteLoading,
  RouteNotFound,
} from "@/components/layout/RouteState";
import PageShell from "@/components/layout/PageShell";
import ArcHeader from "@/components/storyarcs/ArcHeader";
import ArcIssueTable from "@/components/storyarcs/ArcIssueTable";
import ArcMissingSeries from "@/components/storyarcs/ArcMissingSeries";
import EmptyState from "@/components/ui/EmptyState";
import { Skeleton } from "@/components/ui/skeleton";
import { isNotFoundError } from "@/lib/api";

export default function StoryArcDetailPage() {
  const { storyArcId } = useParams<{ storyArcId: string }>();
  const { data, isLoading, error, refetch, isFetching } =
    useStoryArcDetail(storyArcId);

  if (isLoading) {
    return (
      <RouteLoading title={t`Story arc`}>
        <Skeleton className="h-4 w-48" />
        <div className="flex gap-5">
          <Skeleton className="aspect-[2/3] w-24 rounded-md" />
          <div className="flex-1 space-y-3 pt-1">
            <Skeleton className="h-8 w-1/2" />
            <Skeleton className="h-4 w-1/3" />
          </div>
        </div>
        <Skeleton className="h-64 w-full rounded-md" />
      </RouteLoading>
    );
  }

  if (error && !data && !isNotFoundError(error)) {
    return (
      <RouteError
        title={t`Story arc`}
        message={t`Unable to load story arc`}
        error={error}
        onRetry={() => void refetch()}
        isRetrying={isFetching}
      />
    );
  }

  if (!data) {
    return (
      <RouteNotFound
        title={t`Story arc not found`}
        description={t`It may have been deleted, or the link points to an arc this library never had.`}
        links={[{ label: t`Back to story arcs`, to: "/story-arcs" }]}
      />
    );
  }

  return (
    <PageShell>
      <div className="overflow-x-hidden pb-8">
        <ArcHeader arc={data.arc} />

        {data.missing.length > 0 && (
          <ArcMissingSeries
            storyArcId={data.arc.StoryArcID}
            missing={data.missing}
          />
        )}

        <section aria-label={t`Reading order`} className="mt-6">
          <div className="px-8">
            <SectionHeader
              title={t`Reading order`}
              meta={plural(data.issues.length, {
                one: "# issue",
                other: "# issues",
              })}
            />
          </div>
          {data.issues.length > 0 ? (
            <ArcIssueTable
              issues={data.issues}
              storyArcId={data.arc.StoryArcID}
            />
          ) : (
            <EmptyState
              variant="custom"
              icon={BookMarked}
              eyebrow={t`ARC · EMPTY`}
              title={t`No issues in this arc yet`}
              description={t`Refresh the arc to pull its reading order from ComicVine.`}
            />
          )}
        </section>
      </div>
    </PageShell>
  );
}
