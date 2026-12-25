// @vitest-environment jsdom
// Tests for the provider-path locks banner: it renders one row per locked path with
// reason and age, reopens through the POST route, and disappears when nothing is
// locked. The wording contract matters: no "breaker" jargon, and the CLI hint names
// the exact reopen command (Evan, 2026-11-20).

import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";

import { I18nProvider } from "@/i18n";
import { ProviderLocksBanner } from "./ProviderLocksBanner";
import {
  fetchProviderLocks,
  reopenProviderPath,
  type LockedProviderPath,
  type ProviderLocksResponse,
} from "@/lib/provider-locks";

vi.mock("@/lib/provider-locks", () => ({
  fetchProviderLocks: vi.fn(),
  reopenProviderPath: vi.fn(),
}));

let container: HTMLDivElement;
let root: Root;

function lock(overrides: Partial<LockedProviderPath> = {}): LockedProviderPath {
  return {
    path: "claude-sub",
    class: "billing",
    reason: "monthly spend limit",
    source: "HTTP 502 wrapping 429: monthly spend limit",
    component: "agent-loop",
    locked_at: Date.now() / 1000 - 3600,
    expires_at: null,
    age_seconds: 3600,
    age: "1h",
    text: "claude-sub: billing — monthly spend limit (1h)",
    ...overrides,
  };
}

function payload(locks: LockedProviderPath[]): ProviderLocksResponse {
  return { locked_paths: locks };
}

async function render() {
  container = document.createElement("div");
  document.body.append(container);
  root = createRoot(container);
  await act(async () =>
    root.render(
      <I18nProvider>
        <ProviderLocksBanner />
      </I18nProvider>,
    ),
  );
}

beforeEach(() => {
  vi.mocked(fetchProviderLocks).mockReset();
  vi.mocked(reopenProviderPath).mockReset();
});

afterEach(async () => {
  await act(async () => root?.unmount());
  container?.remove();
});

describe("ProviderLocksBanner", () => {
  it("renders nothing while no path is locked", async () => {
    vi.mocked(fetchProviderLocks).mockResolvedValue(payload([]));
    await render();
    expect(container.querySelector('[data-testid="provider-locks-banner"]')).toBeNull();
  });

  it("lists each locked path with class, reason, age, and the reopen command", async () => {
    vi.mocked(fetchProviderLocks).mockResolvedValue(
      payload([lock(), lock({ path: "openrouter", class: "rate_limit", reason: "reset 21:00Z", age: "12m" })]),
    );
    await render();
    const rows = container.querySelectorAll('[data-testid="provider-locks-list"] li');
    expect(rows).toHaveLength(2);
    expect(rows[0].textContent).toContain("claude-sub");
    expect(rows[0].textContent).toContain("billing");
    expect(rows[0].textContent).toContain("monthly spend limit");
    expect(rows[0].textContent).toContain("1h");
    expect(rows[1].textContent).toContain("openrouter");
    // The wording contract: plain words, and the exact terminal command.
    expect(container.textContent).not.toContain("breaker");
    expect(container.textContent).toContain("hermes providers --reopen");
  });

  it("reopens a path through the POST route and hides when the last lock clears", async () => {
    vi.mocked(fetchProviderLocks).mockResolvedValue(payload([lock()]));
    vi.mocked(reopenProviderPath).mockResolvedValue(payload([]));
    await render();
    const button = container.querySelector("button");
    expect(button?.textContent).toContain("Reopen");
    await act(async () => {
      button!.click();
    });
    expect(reopenProviderPath).toHaveBeenCalledWith("claude-sub");
    expect(container.querySelector('[data-testid="provider-locks-banner"]')).toBeNull();
  });

  it("surfaces the server's sentence when a reopen is refused", async () => {
    vi.mocked(fetchProviderLocks).mockResolvedValue(payload([lock()]));
    vi.mocked(reopenProviderPath).mockRejectedValue(new Error("matches several locks"));
    await render();
    await act(async () => {
      container.querySelector("button")!.click();
    });
    const error = container.querySelector('[data-testid="provider-locks-error"]');
    expect(error?.textContent).toContain("matches several locks");
    // The banner stays: the path is still locked.
    expect(container.querySelector('[data-testid="provider-locks-banner"]')).not.toBeNull();
  });
});
