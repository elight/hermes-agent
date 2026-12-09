/** Wire types and calls for /api/provider-locks (hermes_cli/web_routers/provider_locks.py).
 *
 *  A provider path is closed after a failure the provider says will not lift on retry (a spend
 *  cap, an exhausted account). Every Hermes process refuses that path before dialing until an
 *  operator reopens it — see agent/provider_locks.py. Sibling module by file-size rule: api.ts
 *  is over its line cap, so new API helpers land beside it. */

import { fetchJSON } from "@/lib/api";

export interface LockedProviderPath {
  path: string;
  /** "billing" waits for a human; a transient class carries expires_at. */
  class: string;
  reason: string;
  source: string;
  component: string;
  locked_at: number;
  expires_at: number | null;
  age_seconds: number;
  /** The age in operator units ("3d 4h", "12m"), already worked out server-side. */
  age: string;
  text: string;
}

export interface ProviderLocksResponse {
  locked_paths: LockedProviderPath[];
}

export function fetchProviderLocks(): Promise<ProviderLocksResponse> {
  return fetchJSON<ProviderLocksResponse>("/api/provider-locks");
}

/** Reopen one path. The backend answers 404 for a name that is not locked and 409 when the
 *  name matches several locks; both arrive as thrown ApiErrors with the server's sentence. */
export function reopenProviderPath(
  path: string,
): Promise<ProviderLocksResponse> {
  return fetchJSON<ProviderLocksResponse>("/api/provider-locks/reopen", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ path }),
  });
}
