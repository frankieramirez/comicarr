import { t } from "@lingui/core/macro";
import { Badge } from "@/components/ui/badge";

/** Marks a series as manga or comic. Every other kind reads as a comic. */
export default function KindBadge({
  kind,
  className,
}: {
  kind?: string | null;
  className?: string;
}) {
  return (
    <Badge className={className}>
      {kind === "manga" ? t`Manga` : t`Comic`}
    </Badge>
  );
}
