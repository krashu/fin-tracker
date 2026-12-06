import { http, HttpResponse } from "msw";
import { beforeEach, describe, expect, it, vi } from "vitest";

import RegisterPage from "./page";
import { AuthProvider } from "@/components/auth/auth-provider";
import { renderWithProviders, screen, waitFor } from "@/tests/helpers/test-utils";
import { mockUser } from "@/tests/mocks/handlers";
import { server } from "@/tests/mocks/server";

const { replace } = vi.hoisted(() => ({ replace: vi.fn() }));
vi.mock("next/navigation", () => ({ useRouter: () => ({ replace }) }));

describe("RegisterPage demo privacy behavior", () => {
  beforeEach(() => {
    replace.mockClear();
    window.localStorage.clear();
  });

  it("does not force balance-hidden = \"0\" when clicking Explore Demo Account (unset stays unset)", async () => {
    server.use(
      http.get("*/api/v1/auth/me", () =>
        HttpResponse.json({ detail: "Not authenticated" }, { status: 401 }),
      ),
      http.get("*/api/v1/auth/config", () =>
        HttpResponse.json({
          demo_login_enabled: true,
          guest_sandbox_enabled: false,
          registration_enabled: false,
        }),
      ),
      http.post("*/api/v1/auth/demo-session", () =>
        HttpResponse.json({ ...mockUser, is_guest: true }),
      ),
    );

    const { user } = renderWithProviders(
      <AuthProvider>
        <RegisterPage />
      </AuthProvider>,
    );
    window.localStorage.removeItem("balance-hidden");

    const demoButton = await screen.findByRole("button", {
      name: "Explore Demo Account",
    });
    await user.click(demoButton);

    await waitFor(() => expect(replace).toHaveBeenCalledWith("/dashboard"));
    expect(window.localStorage.getItem("balance-hidden")).toBeNull();
  });

  it("preserves balance-hidden = \"1\" when clicking Explore Demo Account", async () => {
    server.use(
      http.get("*/api/v1/auth/me", () =>
        HttpResponse.json({ detail: "Not authenticated" }, { status: 401 }),
      ),
      http.get("*/api/v1/auth/config", () =>
        HttpResponse.json({
          demo_login_enabled: true,
          guest_sandbox_enabled: false,
          registration_enabled: false,
        }),
      ),
      http.post("*/api/v1/auth/demo-session", () =>
        HttpResponse.json({ ...mockUser, is_guest: true }),
      ),
    );

    const { user } = renderWithProviders(
      <AuthProvider>
        <RegisterPage />
      </AuthProvider>,
      { initialBalanceHidden: true },
    );

    const demoButton = await screen.findByRole("button", {
      name: "Explore Demo Account",
    });
    await user.click(demoButton);

    await waitFor(() => expect(replace).toHaveBeenCalledWith("/dashboard"));
    expect(window.localStorage.getItem("balance-hidden")).toBe("1");
  });
});
