import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { App } from "./App";

function mockJsonResponse(body: unknown, ok = true, status = 200): Response {
  return {
    ok,
    status,
    json: async () => body,
  } as Response;
}

describe("App editorial foundation shell", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("renders branding, editorial heading, and healthy backend status", async () => {
    const fetchMock = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(
        mockJsonResponse({ status: "ok", service: "MeetMind", environment: "development" }),
      )
      .mockResolvedValueOnce(
        mockJsonResponse({ status: "ready", database: "ok", pgvector_enabled: true }),
      );
    vi.stubGlobal("fetch", fetchMock);

    render(<App />);

    expect(screen.getByText("MeetMind")).toBeInTheDocument();
    expect(
      screen.getByRole("heading", { name: /quiet clarity for every conversation/i }),
    ).toBeInTheDocument();

    await waitFor(() => {
      expect(screen.getByText("Online (development)")).toBeInTheDocument();
    });
    expect(screen.getByText("Connected")).toBeInTheDocument();
    expect(screen.getByText("Enabled")).toBeInTheDocument();
  });

  it("reports unavailable database when readiness endpoint returns 503", async () => {
    const fetchMock = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(
        mockJsonResponse({ status: "ok", service: "MeetMind", environment: "development" }),
      )
      .mockResolvedValueOnce(
        mockJsonResponse(
          { status: "unavailable", database: "unavailable", pgvector_enabled: false },
          false,
          503,
        ),
      );
    vi.stubGlobal("fetch", fetchMock);

    render(<App />);

    await waitFor(() => {
      expect(screen.getByText("Online (development)")).toBeInTheDocument();
    });
    expect(screen.getByText("Unavailable")).toBeInTheDocument();
    expect(screen.getByText("Pending")).toBeInTheDocument();
  });

  it("handles unreachable backend gracefully and supports manual refresh", async () => {
    const user = userEvent.setup();
    const fetchMock = vi
      .fn<typeof fetch>()
      .mockRejectedValueOnce(new TypeError("Failed to fetch"))
      .mockResolvedValueOnce(
        mockJsonResponse({ status: "ok", service: "MeetMind", environment: "development" }),
      )
      .mockResolvedValueOnce(
        mockJsonResponse({ status: "ready", database: "ok", pgvector_enabled: false }),
      );
    vi.stubGlobal("fetch", fetchMock);

    render(<App />);

    await waitFor(() => {
      expect(screen.getByText("Unreachable")).toBeInTheDocument();
    });
    expect(screen.getByText("Unknown")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /refresh status/i }));

    await waitFor(() => {
      expect(screen.getByText("Online (development)")).toBeInTheDocument();
    });
    expect(screen.getByText("Connected")).toBeInTheDocument();
    expect(screen.getByText("Not migrated")).toBeInTheDocument();
  });
});
