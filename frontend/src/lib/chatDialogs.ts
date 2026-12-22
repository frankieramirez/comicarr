import { ph, t } from "@lingui/core/macro";
import { useConfirm } from "@/components/ui/confirm-dialog";

/** Ask for a chat's new title. Returns the new title, or null when cancelled or unchanged. */
export function promptChatTitle(currentTitle: string): string | null {
  const title = window.prompt(t`Rename chat`, currentTitle)?.trim();
  if (!title || title === currentTitle) return null;
  return title;
}

/** Ask before deleting a chat. Shared by the workspace header and the thread rail. */
export function useConfirmChatDelete(): (title: string) => Promise<boolean> {
  const confirm = useConfirm();
  return (title) =>
    confirm({
      title: t`Delete “${ph({ title })}”?`,
      description: t`This also removes its images.`,
      confirmLabel: t`Delete`,
      tone: "destructive",
    });
}
