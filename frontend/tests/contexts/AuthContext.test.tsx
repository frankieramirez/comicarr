import { useState } from "react";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import { describe, expect, it } from "vitest";

import { AuthProvider, useAuth } from "@/contexts/AuthContext";
import { server } from "../mocks/server";

function AuthProbe() {
  const { isAuthenticated, isLoading, logout } = useAuth();
  const [logoutResult, setLogoutResult] = useState("not-requested");

  return (
    <>
      <div>
        {isLoading
          ? "loading"
          : isAuthenticated
            ? "authenticated"
            : "signed-out"}
      </div>
      <div>{logoutResult}</div>
      <button
        type="button"
        onClick={async () => {
          const result = await logout();
          setLogoutResult(
            result.success ? "logout-succeeded" : "logout-failed",
          );
        }}
      >
        Log out
      </button>
    </>
  );
}

describe("AuthContext logout", () => {
  it("keeps the user authenticated when durable revocation fails", async () => {
    server.use(
      http.post("/api/auth/logout", () =>
        HttpResponse.json(
          { success: false, error: "Unable to revoke active sessions" },
          { status: 500 },
        ),
      ),
    );
    render(
      <AuthProvider>
        <AuthProbe />
      </AuthProvider>,
    );

    await screen.findByText("authenticated");
    fireEvent.click(screen.getByRole("button", { name: "Log out" }));

    await screen.findByText("logout-failed");
    expect(screen.getByText("authenticated")).toBeTruthy();
  });

  it("clears the user only after durable revocation succeeds", async () => {
    render(
      <AuthProvider>
        <AuthProbe />
      </AuthProvider>,
    );

    await screen.findByText("authenticated");
    fireEvent.click(screen.getByRole("button", { name: "Log out" }));

    await waitFor(() => {
      expect(screen.getByText("logout-succeeded")).toBeTruthy();
      expect(screen.getByText("signed-out")).toBeTruthy();
    });
  });

  it("clears local auth when the server session is already invalid", async () => {
    server.use(
      http.post("/api/auth/logout", () =>
        HttpResponse.json(
          { detail: "Session expired or invalid" },
          { status: 401 },
        ),
      ),
    );
    render(
      <AuthProvider>
        <AuthProbe />
      </AuthProvider>,
    );

    await screen.findByText("authenticated");
    fireEvent.click(screen.getByRole("button", { name: "Log out" }));

    await waitFor(() => {
      expect(screen.getByText("logout-succeeded")).toBeTruthy();
      expect(screen.getByText("signed-out")).toBeTruthy();
    });
  });
});

describe("AuthContext session check", () => {
  it("does not wait for a check of the download folders", async () => {
    server.use(
      http.get("/api/system/diagnostics", ({ request }) =>
        // A download folder on a share that stopped answering.
        new URL(request.url).searchParams.get("include_acquisition") === "false"
          ? HttpResponse.json({ db_empty: false, migration_dismissed: false })
          : new Promise<never>(() => {}),
      ),
    );
    render(
      <AuthProvider>
        <AuthProbe />
      </AuthProvider>,
    );

    await screen.findByText("authenticated");
  });
});

describe("AuthContext login", () => {
  function LoginProbe() {
    const { isLoading, isAuthenticated, needsMigration, login } = useAuth();
    return (
      <>
        <div>{isLoading ? "loading" : isAuthenticated ? "in" : "out"}</div>
        <div>{needsMigration ? "wizard" : "no-wizard"}</div>
        <button type="button" onClick={() => void login("me", "secret")}>
          Sign in
        </button>
      </>
    );
  }

  async function signInWith(diagnostics: () => Response) {
    server.use(
      http.get("/api/auth/check-session", () =>
        HttpResponse.json({ authenticated: false }),
      ),
      http.post("/api/auth/login", () =>
        HttpResponse.json({ success: true, username: "me" }),
      ),
      http.get("/api/system/diagnostics", diagnostics),
    );
    render(
      <AuthProvider>
        <LoginProbe />
      </AuthProvider>,
    );
    await screen.findByText("out");
    fireEvent.click(screen.getByRole("button", { name: "Sign in" }));
    await screen.findByText("in");
  }

  it("offers the Mylar3 import right after the first sign in", async () => {
    await signInWith(() =>
      HttpResponse.json({ db_empty: true, migration_dismissed: false }),
    );
    expect(await screen.findByText("wizard")).toBeTruthy();
  });

  it("signs in when the question about the import fails", async () => {
    await signInWith(() => HttpResponse.error());
    expect(screen.getByText("no-wizard")).toBeTruthy();
  });
});
