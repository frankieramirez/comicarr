/**
 * Copy text to the clipboard. True when it worked.
 *
 * Browsers offer `navigator.clipboard` only on HTTPS and localhost, and many
 * installs are opened over plain HTTP on a LAN address, so this falls back to
 * copying a hidden selection.
 */
export async function copyText(text: string): Promise<boolean> {
  if (navigator.clipboard) {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch (error) {
      console.warn("Clipboard write failed, trying a selection", error);
    }
  }
  return copySelection(text);
}

function copySelection(text: string): boolean {
  if (typeof document.execCommand !== "function") return false;
  const previousFocus = document.activeElement;
  const field = document.createElement("textarea");
  field.value = text;
  field.readOnly = true;
  field.style.position = "fixed";
  field.style.opacity = "0";
  // A dialog or popover traps focus, so the field has to sit inside it.
  const host = previousFocus?.closest('[role="dialog"]') ?? document.body;
  host.appendChild(field);
  try {
    field.focus();
    field.select();
    return document.execCommand("copy");
  } catch (error) {
    console.warn("Copy failed", error);
    return false;
  } finally {
    field.remove();
    if (previousFocus instanceof HTMLElement) previousFocus.focus();
  }
}
