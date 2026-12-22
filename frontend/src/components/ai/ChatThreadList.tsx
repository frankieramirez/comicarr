import { ph, plural, t } from "@lingui/core/macro";
import { Trans } from "@lingui/react/macro";
import { useMemo, useState } from "react";
import { Avatar, AvatarFallback } from "@/components/ui/avatar";
import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuGroup,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Kbd } from "@/components/ui/kbd";
import { useAuth } from "@/contexts/AuthContext";
import { promptChatTitle, useConfirmChatDelete } from "@/lib/chatDialogs";
import type { ChatThreadSummary } from "@/types/chat";
import {
  ArrowLeft,
  LoaderCircle,
  MessageSquareText,
  MoreHorizontal,
  Pencil,
  Plus,
  Search,
  Trash2,
} from "lucide-react";
import { formatDate } from "@/lib/intl";

interface ChatThreadListProps {
  threads: ChatThreadSummary[];
  selectedId?: string;
  hasMore: boolean;
  isLoading: boolean;
  isLoadingMore: boolean;
  error?: string;
  /** Active series the assistant can read, shown under the workspace name. */
  seriesIndexed?: number;
  onBack: () => void;
  onNew: () => void;
  onSelect: (threadId: string) => void;
  onRename: (threadId: string, title: string) => Promise<void>;
  onDelete: (threadId: string) => Promise<void>;
  onLoadMore: () => void;
  onRetry: () => void;
}

function formatThreadTime(value: string): string {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "";
  const now = new Date();
  if (date.toDateString() === now.toDateString()) {
    return formatDate(date, { hour: "numeric", minute: "2-digit" });
  }
  return formatDate(date, { month: "short", day: "numeric" });
}

/** Bucket a thread by how recently it was touched, newest bucket first. */
function threadBucket(value: string): "today" | "yesterday" | "earlier" {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "earlier";
  const now = new Date();
  if (date.toDateString() === now.toDateString()) return "today";
  const yesterday = new Date(now);
  yesterday.setDate(now.getDate() - 1);
  if (date.toDateString() === yesterday.toDateString()) return "yesterday";
  return "earlier";
}

const BUCKET_ORDER = ["today", "yesterday", "earlier"] as const;

function bucketLabel(bucket: (typeof BUCKET_ORDER)[number]): string {
  if (bucket === "today") return t`Today`;
  if (bucket === "yesterday") return t`Yesterday`;
  return t`Earlier`;
}

export function ChatThreadList({
  threads,
  selectedId,
  hasMore,
  isLoading,
  isLoadingMore,
  error,
  seriesIndexed,
  onBack,
  onNew,
  onSelect,
  onRename,
  onDelete,
  onLoadMore,
  onRetry,
}: ChatThreadListProps) {
  const { user } = useAuth();
  const confirmDelete = useConfirmChatDelete();
  const [busyId, setBusyId] = useState<string>();
  const [filter, setFilter] = useState("");

  const username = user?.username || "admin";
  const query = filter.trim().toLowerCase();
  const matches = useMemo(
    () =>
      query
        ? threads.filter((thread) => thread.title.toLowerCase().includes(query))
        : threads,
    [threads, query],
  );
  const groups = useMemo(
    () =>
      BUCKET_ORDER.map((label) => ({
        label,
        threads: matches.filter(
          (thread) => threadBucket(thread.updated_at) === label,
        ),
      })).filter((group) => group.threads.length > 0),
    [matches],
  );

  return (
    <div className="flex size-full min-h-0 flex-col bg-surface-1">
      <div className="flex h-14 shrink-0 items-center gap-2.5 border-b border-border-subtle px-3">
        <Button
          type="button"
          variant="ghost"
          size="icon-sm"
          aria-label={t`Back to Comicarr`}
          onClick={onBack}
        >
          <ArrowLeft />
        </Button>
        <div className="min-w-0">
          <div className="text-[13px] font-semibold tracking-tight">
            <Trans>Ask Comicarr</Trans>
          </div>
          <div className="mono-meta">
            {seriesIndexed === undefined
              ? t`library assistant`
              : plural(seriesIndexed, {
                  one: "# series indexed",
                  other: "# series indexed",
                })}
          </div>
        </div>
      </div>

      <div className="flex flex-col gap-2 px-3 pt-3 pb-2">
        <Button
          type="button"
          variant="outline"
          size="toolbar"
          className="w-full justify-start bg-surface-2"
          onClick={onNew}
        >
          <Plus />
          <span className="flex-1 text-start">
            <Trans>New chat</Trans>
          </span>
          <Kbd>⌘⇧K</Kbd>
        </Button>
        <div className="flex h-8 items-center gap-2 rounded-control border border-border-strong bg-surface-2 px-2.5 focus-within:border-border-emphasis">
          <Search className="size-3.5 shrink-0 text-muted-foreground" />
          <input
            type="search"
            value={filter}
            aria-label={t`Search chats`}
            placeholder={t`Search chats`}
            className="min-w-0 flex-1 bg-transparent text-[13px] outline-none placeholder:text-muted-foreground"
            onChange={(event) => setFilter(event.target.value)}
          />
        </div>
      </div>

      <div className="flex-1 overflow-y-auto px-2 pb-2">
        {isLoading ? (
          <div className="flex h-full items-center justify-center text-muted-foreground">
            <LoaderCircle className="animate-spin" />
            <span className="sr-only">
              <Trans>Loading saved chats</Trans>
            </span>
          </div>
        ) : error ? (
          <div className="flex h-full flex-col items-center justify-center gap-3 px-5 text-center text-sm text-muted-foreground">
            <p>{error}</p>
            <Button type="button" variant="outline" size="sm" onClick={onRetry}>
              <Trans>Try again</Trans>
            </Button>
          </div>
        ) : threads.length === 0 ? (
          <div className="flex h-full flex-col items-center justify-center px-5 text-center text-sm text-muted-foreground">
            <MessageSquareText className="mb-3" />
            <Trans>Saved conversations appear here.</Trans>
          </div>
        ) : matches.length === 0 ? (
          <div className="px-3 py-6 text-center text-sm text-muted-foreground">
            {t`No chats match “${ph({ filter: filter.trim() })}”.`}
          </div>
        ) : (
          <div className="flex flex-col gap-3.5">
            {groups.map((group) => (
              <div key={group.label} className="flex flex-col gap-0.5">
                <div className="mono-label px-2 pt-1.5 pb-1">
                  {bucketLabel(group.label)}
                </div>
                {group.threads.map((thread) => {
                  const active = thread.id === selectedId;
                  return (
                    <div
                      key={thread.id}
                      className="group flex items-center rounded-md hover:bg-surface-2 data-[active=true]:bg-surface-2"
                      data-active={active}
                    >
                      <Button
                        type="button"
                        variant="ghost"
                        className="h-auto min-w-0 flex-1 flex-col items-start gap-0.5 rounded-md px-2.5 py-2 text-start whitespace-normal hover:bg-transparent"
                        onClick={() => onSelect(thread.id)}
                      >
                        <span className="block w-full truncate text-[13px] font-medium">
                          {thread.title}
                        </span>
                        <span className="mono-meta block w-full truncate">
                          {plural(thread.message_count, {
                            one: `# msg · ${formatThreadTime(thread.updated_at)}`,
                            other: `# msgs · ${formatThreadTime(thread.updated_at)}`,
                          })}
                        </span>
                      </Button>
                      <DropdownMenu>
                        <DropdownMenuTrigger
                          render={
                            <Button
                              type="button"
                              variant="ghost"
                              size="icon-sm"
                              aria-label={t`Actions for ${ph({ title: thread.title })}`}
                              className="me-1 shrink-0 opacity-0 group-hover:opacity-100 group-focus-within:opacity-100 data-popup-open:opacity-100"
                            />
                          }
                        >
                          {busyId === thread.id ? (
                            <LoaderCircle className="animate-spin" />
                          ) : (
                            <MoreHorizontal />
                          )}
                        </DropdownMenuTrigger>
                        <DropdownMenuContent align="end">
                          <DropdownMenuGroup>
                            <DropdownMenuItem
                              onClick={() => {
                                const title = promptChatTitle(thread.title);
                                if (!title) return;
                                setBusyId(thread.id);
                                void onRename(thread.id, title).finally(() =>
                                  setBusyId(undefined),
                                );
                              }}
                            >
                              <Pencil />
                              <Trans>Rename</Trans>
                            </DropdownMenuItem>
                            <DropdownMenuItem
                              className="text-destructive focus:text-destructive"
                              onClick={async () => {
                                if (!(await confirmDelete(thread.title)))
                                  return;
                                setBusyId(thread.id);
                                void onDelete(thread.id).finally(() =>
                                  setBusyId(undefined),
                                );
                              }}
                            >
                              <Trash2 />
                              <Trans>Delete</Trans>
                            </DropdownMenuItem>
                          </DropdownMenuGroup>
                        </DropdownMenuContent>
                      </DropdownMenu>
                    </div>
                  );
                })}
              </div>
            ))}
            {hasMore && !query && (
              <Button
                type="button"
                variant="ghost"
                disabled={isLoadingMore}
                onClick={onLoadMore}
              >
                {isLoadingMore && (
                  <LoaderCircle
                    data-icon="inline-start"
                    className="animate-spin"
                  />
                )}
                <Trans>Load older chats</Trans>
              </Button>
            )}
          </div>
        )}
      </div>

      <div className="flex shrink-0 items-center gap-2.5 border-t border-border-subtle px-3 py-2.5">
        <Avatar className="size-6.5">
          <AvatarFallback className="bg-linear-to-br from-primary to-chart-2 text-[10px] font-semibold text-primary-foreground">
            {username.slice(0, 2).toUpperCase()}
          </AvatarFallback>
        </Avatar>
        <span className="min-w-0 flex-1 truncate text-[13px] text-muted-foreground">
          {username}
        </span>
      </div>
    </div>
  );
}
