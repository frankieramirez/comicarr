/** The address other programs reach Comicarr at: origin, then `HTTP_ROOT`, without a last slash. */
export function serverUrl(origin: string, httpRoot?: string | null): string {
  const root = (httpRoot ?? "").trim().replace(/^\/+|\/+$/g, "");
  return `${origin.replace(/\/+$/, "")}${root ? `/${root}` : ""}`;
}
