"use client";

import { t } from "@lingui/core/macro";
import { useCallback, useRef, useState } from "react";
import { useToast } from "@/components/ui/toast";
import { copyText } from "@/lib/copyText";

/** Copy with a three-second "copied" state, and an error toast on failure. */
export function useCopyToClipboard() {
  const [text, setText] = useState<string | null>(null);
  const resetTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const { addToast } = useToast();

  const copy = useCallback(
    async (text: string) => {
      const copied = await copyText(text);
      if (resetTimer.current !== null) clearTimeout(resetTimer.current);
      if (!copied) {
        setText(null);
        addToast({
          type: "error",
          message: t`Couldn't copy. Select the text and copy it yourself.`,
        });
        return false;
      }
      setText(text);
      resetTimer.current = setTimeout(() => setText(null), 3000);
      return true;
    },
    [addToast],
  );

  return { text, copy, isCopied: text !== null };
}
