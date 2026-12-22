/**
 * The switch for the mock library in `lib/mockData.ts`.
 *
 * Only `npm run dev` and a build made with `VITE_ENABLE_MOCK=1` (used for the
 * website screenshots) can turn it on. In any other build MOCK_AVAILABLE is
 * the constant `false`, so the bundler drops the import of the mock data and
 * `?mock=1` does nothing.
 */
export const MOCK_AVAILABLE: boolean =
  import.meta.env.DEV || import.meta.env.VITE_ENABLE_MOCK === "1";

/**
 * Return true when mock mode is enabled via `?mock=1` URL param (persisted
 * in localStorage) or manual `localStorage.setItem('comicarr:mock','1')`.
 */
function mockRequested(): boolean {
  if (typeof window === "undefined") return false;

  let paramMock: "1" | "0" | null = null;
  try {
    const params = new URLSearchParams(window.location.search);
    const raw = params.get("mock");
    if (raw === "1") paramMock = "1";
    else if (raw === "0") paramMock = "0";
  } catch (ignored) {
    void ignored;
  }

  try {
    if (paramMock === "1") {
      localStorage.setItem("comicarr:mock", "1");
      return true;
    }
    if (paramMock === "0") {
      localStorage.removeItem("comicarr:mock");
      return false;
    }
    return localStorage.getItem("comicarr:mock") === "1";
  } catch {
    return paramMock === "1";
  }
}

export function isMockEnabled(): boolean {
  return MOCK_AVAILABLE && mockRequested();
}

/** The mock answer for a request, or undefined to send the real one. */
export async function mockResponse(
  method: string,
  path: string,
  body?: object | null,
): Promise<unknown> {
  if (import.meta.env.DEV || import.meta.env.VITE_ENABLE_MOCK === "1") {
    if (!mockRequested()) return undefined;
    const { mockApiResponse } = await import("@/lib/mockData");
    return mockApiResponse(method, path, body);
  }
  return undefined;
}
