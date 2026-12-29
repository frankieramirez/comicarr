import { ph, t } from "@lingui/core/macro";
/**
 * Comicarr API Client
 * Handles all API calls to the Comicarr backend
 */

import type { LoginResponse, LogoutResponse, SessionResponse } from "@/types";
import { isMockEnabled, mockResponse } from "@/lib/mockMode";

const AUTH_BASE = "/api/auth";

/** Common headers for all requests — includes CSRF protection header */
const COMMON_HEADERS: Record<string, string> = {
  "X-Requested-With": "ComicarrFrontend",
};

const SENSITIVE_ERROR_BODY_KEY =
  /(?:api[_-]?key|authorization|cookie|credential|password|secret|token|url|uri)/i;
const MAX_ERROR_BODY_DEPTH = 4;
const MAX_ERROR_BODY_ITEMS = 50;
const MAX_ERROR_BODY_STRING_LENGTH = 2_000;

export type ApiErrorBody = Record<string, unknown>;

function sanitizeErrorBodyValue(value: unknown, depth = 0): unknown {
  if (value === null || typeof value === "boolean") return value;
  if (typeof value === "number")
    return Number.isFinite(value) ? value : undefined;
  if (typeof value === "string") {
    return value.slice(0, MAX_ERROR_BODY_STRING_LENGTH);
  }
  if (depth >= MAX_ERROR_BODY_DEPTH) return undefined;
  if (Array.isArray(value)) {
    return value
      .slice(0, MAX_ERROR_BODY_ITEMS)
      .map((item) => sanitizeErrorBodyValue(item, depth + 1))
      .filter((item) => item !== undefined);
  }
  if (!value || typeof value !== "object") return undefined;

  const sanitized: ApiErrorBody = {};
  for (const [key, item] of Object.entries(value).slice(
    0,
    MAX_ERROR_BODY_ITEMS,
  )) {
    if (SENSITIVE_ERROR_BODY_KEY.test(key)) continue;
    const sanitizedValue = sanitizeErrorBodyValue(item, depth + 1);
    if (sanitizedValue !== undefined) sanitized[key] = sanitizedValue;
  }
  return sanitized;
}

/**
 * Retain useful response metadata for UI recovery without retaining credentials,
 * transport URLs, or arbitrarily deep/unbounded server payloads.
 */
export function sanitizeApiErrorBody(value: unknown): ApiErrorBody | undefined {
  const sanitized = sanitizeErrorBodyValue(value);
  return sanitized && !Array.isArray(sanitized) && typeof sanitized === "object"
    ? (sanitized as ApiErrorBody)
    : undefined;
}

/**
 * User-friendly error messages for common HTTP status codes
 */
const HTTP_ERROR_MESSAGES: Record<number, string> = {
  400: "The request was invalid. Please check your input and try again.",
  401: "Your session has expired. Please log in again.",
  403: "You don't have permission to perform this action.",
  404: "The requested resource was not found.",
  408: "The request timed out. Please try again.",
  429: "Too many requests. Please wait a moment and try again.",
  500: "The server encountered an error. Please try again later.",
  502: "Unable to reach the server. Please check your connection.",
  503: "The service is temporarily unavailable. Please try again later.",
  504: "The server took too long to respond. Please try again.",
};

/**
 * API Error class with user-friendly messages
 */
export class ApiError extends Error {
  status: number;
  userMessage: string;
  isRetryable: boolean;
  body?: ApiErrorBody;

  constructor(status: number, originalMessage?: string, body?: ApiErrorBody) {
    const defaultMessage =
      HTTP_ERROR_MESSAGES[status] ||
      t`An unexpected error occurred (${status}). Please try again.`;
    const userMessage =
      originalMessage && originalMessage.trim()
        ? originalMessage
        : defaultMessage;

    super(userMessage);
    this.name = "ApiError";
    this.status = status;
    this.userMessage = userMessage;
    this.body = body ? sanitizeApiErrorBody(body) : undefined;
    this.isRetryable = status >= 500 || status === 408 || status === 429;
  }
}

/**
 * Get a user-friendly error message from any error
 */
/** The error's own message, for "Failed to …: {error}" toasts. */
export function errorText(error: unknown): string {
  return error instanceof Error ? error.message : t`Unknown error`;
}

export function getErrorMessage(error: unknown): string {
  if (error instanceof ApiError) {
    return error.userMessage;
  }
  if (error instanceof Error) {
    if (error.message.includes("fetch") || error.message.includes("network")) {
      return t`Unable to connect to the server. Please check your internet connection.`;
    }
    const httpMatch = error.message.match(/HTTP error! status: (\d+)/);
    if (httpMatch) {
      const status = parseInt(httpMatch[1], 10);
      return HTTP_ERROR_MESSAGES[status] || error.message;
    }
    return error.message;
  }
  return t`An unexpected error occurred. Please try again.`;
}

/**
 * Check if an error is retryable
 */
export function isRetryableError(error: unknown): boolean {
  if (error instanceof ApiError) {
    return error.isRetryable;
  }
  if (error instanceof Error) {
    const httpMatch = error.message.match(/HTTP error! status: (\d+)/);
    if (httpMatch) {
      const status = parseInt(httpMatch[1], 10);
      return status >= 500 || status === 408 || status === 429;
    }
    if (error.message.includes("fetch") || error.message.includes("network")) {
      return true;
    }
  }
  return false;
}

/**
 * True when Comicarr itself gave no answer: the connection failed, or a reverse
 * proxy sent its own 502 to 504 page. Comicarr's own errors carry a JSON body.
 */
export function isUnreachableError(error: unknown): boolean {
  if (error instanceof ApiError) return error.status > 500 && !error.body;
  return error instanceof TypeError;
}

/** True when the failure is a missing record, not a transient load error. */
export function isNotFoundError(error: unknown): boolean {
  if (error instanceof ApiError) {
    return error.status === 404;
  }
  if (error instanceof Error) {
    const httpMatch = error.message.match(/HTTP error! status: (\d+)/);
    if (httpMatch) {
      return parseInt(httpMatch[1], 10) === 404;
    }
  }
  return false;
}

/**
 * Login with username and password
 */
export async function login(
  username: string,
  password: string,
  remember = true,
): Promise<LoginResponse> {
  if (isMockEnabled()) {
    const mocked = await mockResponse("POST", `${AUTH_BASE}/login`);
    if (mocked !== undefined) return mocked as LoginResponse;
  }
  try {
    const url = new URL(`${AUTH_BASE}/login`, window.location.origin);

    const response = await fetch(url, {
      method: "POST",
      headers: {
        ...COMMON_HEADERS,
        "Content-Type": "application/json",
      },
      body: JSON.stringify({ username, password, remember }),
      credentials: "include", // Receive JWT cookie
    });

    if (!response.ok) {
      throw new Error(`HTTP error! status: ${response.status}`);
    }

    const data: LoginResponse = await response.json();
    return data;
  } catch (error) {
    console.error("Login failed:", error);
    return {
      success: false,
      error: error instanceof Error ? error.message : t`Unknown error`,
    };
  }
}

/**
 * Logout the current user
 */
export async function logout(): Promise<LogoutResponse> {
  if (isMockEnabled()) {
    const mocked = await mockResponse("POST", `${AUTH_BASE}/logout`);
    if (mocked !== undefined) return mocked as LogoutResponse;
  }
  try {
    const url = new URL(`${AUTH_BASE}/logout`, window.location.origin);

    const response = await fetch(url, {
      method: "POST",
      headers: COMMON_HEADERS,
      credentials: "include",
    });

    if (response.status === 401) {
      return { success: true };
    }

    if (!response.ok) {
      throw new Error(`HTTP error! status: ${response.status}`);
    }

    const data: LogoutResponse = await response.json();
    return data;
  } catch (error) {
    console.error("Logout failed:", error);
    return {
      success: false,
      error: error instanceof Error ? error.message : t`Unknown error`,
    };
  }
}

/**
 * Check if user has a valid session
 */
export async function checkSession(): Promise<SessionResponse> {
  if (isMockEnabled()) {
    const mocked = await mockResponse("GET", `${AUTH_BASE}/check-session`);
    if (mocked !== undefined) return mocked as SessionResponse;
  }
  try {
    const url = new URL(`${AUTH_BASE}/check-session`, window.location.origin);

    const response = await fetch(url, {
      credentials: "include",
    });

    if (!response.ok) {
      throw new Error(`HTTP error! status: ${response.status}`);
    }

    const data: SessionResponse = await response.json();
    return data;
  } catch (error) {
    console.error("Session check failed:", error);
    return { success: true, authenticated: false };
  }
}

export interface CheckSetupOptions {
  /** When true, network failures assume setup is required (first-run AuthContext load). */
  initialLoad?: boolean;
  /** When true, network failures throw so post-setup restart polling keeps waiting. */
  restartPoll?: boolean;
}

/**
 * Check if initial setup is needed (no credentials configured)
 */
export async function checkSetup(
  options: CheckSetupOptions = {},
): Promise<{ needs_setup: boolean }> {
  if (isMockEnabled()) {
    const mocked = await mockResponse("GET", `${AUTH_BASE}/check-setup`);
    if (mocked !== undefined) return mocked as { needs_setup: boolean };
  }
  try {
    const url = new URL(`${AUTH_BASE}/check-setup`, window.location.origin);
    const response = await fetch(url, {
      headers: COMMON_HEADERS,
      credentials: "include",
    });
    if (!response.ok) {
      if (response.status === 503) {
        return { needs_setup: true };
      }
      throw new Error(`HTTP error! status: ${response.status}`);
    }
    return response.json();
  } catch (error) {
    console.error("Setup check failed:", error);
    if (error instanceof Error && error.message.startsWith("HTTP error!")) {
      throw error;
    }
    if (options.initialLoad) {
      return { needs_setup: true };
    }
    if (options.restartPoll) {
      throw error;
    }
    return { needs_setup: false };
  }
}

/**
 * Lightweight health probe for post-setup restart polling.
 */
export async function checkHealth(): Promise<boolean> {
  try {
    const url = new URL("/api/health", window.location.origin);
    const response = await fetch(url, { credentials: "include" });
    return response.ok;
  } catch (error) {
    console.error("Health check failed:", error);
    return false;
  }
}

/**
 * Set up initial credentials (first-run only)
 */
export async function setupCredentials(
  username: string,
  password: string,
  setupToken?: string,
): Promise<{
  success: boolean;
  error?: string;
  username?: string;
  needs_restart?: boolean;
}> {
  try {
    const url = new URL(`${AUTH_BASE}/setup`, window.location.origin);
    const body: Record<string, string> = { username, password };
    if (setupToken) {
      body.setup_token = setupToken;
    }
    const response = await fetch(url, {
      method: "POST",
      headers: {
        ...COMMON_HEADERS,
        "Content-Type": "application/json",
      },
      body: JSON.stringify(body),
      credentials: "include",
    });
    const data = (await response.json().catch(() => ({}))) as {
      success?: boolean;
      error?: string;
      username?: string;
      needs_restart?: boolean;
    };
    if (!response.ok) {
      if (typeof data.error === "string") {
        return { success: false, error: data.error };
      }
      throw new Error(`HTTP error! status: ${response.status}`);
    }
    return {
      success: data.success ?? true,
      username: data.username,
      needs_restart: data.needs_restart,
    };
  } catch (error) {
    console.error("Setup failed:", error);
    return {
      success: false,
      error: error instanceof Error ? error.message : t`Unknown error`,
    };
  }
}

/**
 * Make a RESTful API request to FastAPI endpoints.
 *
 * All API calls go through this function. Auth is handled by
 * the JWT session cookie (credentials: "include").
 */
export async function apiRequest<T = unknown>(
  method: "GET" | "POST" | "PUT" | "DELETE" | "PATCH",
  path: string,
  body?: object | null,
  signal?: AbortSignal,
  /** Finish the request even when the page is being left. */
  keepalive = false,
): Promise<T> {
  if (isMockEnabled()) {
    const mocked = await mockResponse(method, path, body);
    if (mocked !== undefined) {
      return mocked as T;
    }
  }

  const url = new URL(path, window.location.origin);

  const options: RequestInit = {
    method,
    headers: {
      ...COMMON_HEADERS,
    },
    credentials: "include",
    signal,
    keepalive,
  };

  if (body && method !== "GET") {
    (options.headers as Record<string, string>)["Content-Type"] =
      "application/json";
    options.body = JSON.stringify(body);
  }

  try {
    const response = await fetch(url, options);

    if (!response.ok) {
      let detail: string | undefined;
      let body: ApiErrorBody | undefined;
      try {
        const errBody: unknown = await response.json();
        body = sanitizeApiErrorBody(errBody);
        const errorPayload = errBody as {
          error?: unknown;
          detail?: unknown;
          message?: unknown;
        };
        if (
          typeof errorPayload?.error === "string" &&
          errorPayload.error.trim()
        ) {
          detail = errorPayload.error;
        } else if (
          typeof errorPayload?.detail === "string" &&
          errorPayload.detail.trim()
        ) {
          detail = errorPayload.detail;
        } else if (
          typeof errorPayload?.message === "string" &&
          errorPayload.message.trim()
        ) {
          detail = errorPayload.message;
        }
      } catch (ignored) {
        void ignored;
      }
      throw new ApiError(response.status, detail, body);
    }

    if (response.status === 204) return undefined as T;
    return (await response.json()) as T;
  } catch (error) {
    console.error("API request failed:", { method, path, error });
    throw error;
  }
}

/**
 * GET that gives up after `ms`. A hung request otherwise leaves a page on
 * its loading state forever, with no error and no Retry (#1500). The
 * query's own signal still cancels it as usual.
 */
export function apiGetWithTimeout<T = unknown>(
  path: string,
  ms: number,
  signal?: AbortSignal,
): Promise<T> {
  return apiRequestWithTimeout<T>("GET", path, null, ms, signal);
}

/** `apiRequest` that gives up after `ms`. */
export async function apiRequestWithTimeout<T = unknown>(
  method: "GET" | "POST",
  path: string,
  body: object | null,
  ms: number,
  signal?: AbortSignal,
): Promise<T> {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort("timeout"), ms);
  const cancel = () => controller.abort(signal?.reason);
  signal?.addEventListener("abort", cancel, { once: true });
  let failure: unknown;
  try {
    return await apiRequest<T>(method, path, body, controller.signal);
  } catch (error) {
    failure = error;
  } finally {
    clearTimeout(timer);
    signal?.removeEventListener("abort", cancel);
  }
  if (controller.signal.reason === "timeout") {
    throw new Error(
      t`The server took more than ${ph({ seconds: Math.round(ms / 1000) })} seconds to answer. Try again.`,
    );
  }
  throw failure;
}
