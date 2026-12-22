/** The switch for the mock library in `lib/mockData.ts`, which only `npm run dev` can turn on. */

const STORAGE_KEY = "comicarr:mock";

/** `?mock=1` turns mock mode on and `?mock=0` off; the choice is kept in localStorage. */
export function isMockEnabled(): boolean {
  if (!import.meta.env.DEV) return false;
  const requested = new URLSearchParams(window.location.search).get("mock");
  if (requested === "1") localStorage.setItem(STORAGE_KEY, "1");
  if (requested === "0") localStorage.removeItem(STORAGE_KEY);
  return localStorage.getItem(STORAGE_KEY) === "1";
}

/** The mock answer for a request, or undefined to send the real one. */
export async function mockResponse(
  method: string,
  path: string,
  body?: object | null,
): Promise<unknown> {
  // Spelled out, so a build drops the import and the mock library with it.
  if (!import.meta.env.DEV || !isMockEnabled()) return undefined;
  const { mockApiResponse } = await import("@/lib/mockData");
  return mockApiResponse(method, path, body);
}
