import { useCallback, useEffect, useState } from "react";
import { Lock, RotateCcw } from "lucide-react";
import { useI18n } from "@/i18n";
import {
  fetchProviderLocks,
  reopenProviderPath,
  type LockedProviderPath,
} from "@/lib/provider-locks";

/**
 * App-wide banner for locked provider paths (provider egress lock, 2026-11-20).
 *
 * A path closes itself when the provider says the account cannot serve the traffic at
 * all — a monthly spend cap, exhausted credits — so every Hermes process refuses that
 * path before dialing, instead of every session retrying one dead upstream (the storm
 * that took the box down on 2026-11-20). Only an operator reopens a path, and only once
 * the provider is healthy again, so this banner is state, not a notification: no
 * dismissal. It follows the locks on disk through serve, which owns create/list/clear;
 * the refusal itself happens in each process and does not depend on serve being alive.
 */

const POLL_MS = 15000;

export function ProviderLocksBanner() {
  const { t } = useI18n();
  const [locks, setLocks] = useState<LockedProviderPath[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);

  const refresh = useCallback(async () => {
    try {
      const res = await fetchProviderLocks();
      setLocks(res.locked_paths ?? []);
    } catch {
      // serve transiently unreachable: keep showing what was last known.
    }
  }, []);

  useEffect(() => {
    void refresh();
    const timer = setInterval(() => void refresh(), POLL_MS);
    return () => clearInterval(timer);
  }, [refresh]);

  const reopen = async (path: string) => {
    setBusy(path);
    setError(null);
    try {
      const res = await reopenProviderPath(path);
      setLocks(res.locked_paths ?? []);
    } catch (err) {
      // 404 (already gone) and 409 (name matches several locks) both carry the
      // server's sentence; the list refreshes so a stale row cannot linger.
      setError(err instanceof Error ? err.message : String(err));
      await refresh();
    } finally {
      setBusy(null);
    }
  };

  if (locks.length === 0) return null;

  return (
    <div
      role="alert"
      data-testid="provider-locks-banner"
      className="border-b border-red-500/40 bg-red-500/10 px-4 py-1.5 text-xs text-red-300"
    >
      <div className="flex items-center gap-2">
        <Lock className="h-3.5 w-3.5 shrink-0" />
        <span className="min-w-0 flex-1">
          {t.app.providerPathsLockedBanner ??
            "Provider paths are locked after a provider refused for good (a spend cap, exhausted credits). Requests there stop immediately instead of retrying. Reopen one only when its provider is healthy again."}
        </span>
      </div>
      <ul className="mt-1 space-y-1 pl-5" data-testid="provider-locks-list">
        {locks.map((lock) => (
          <li key={lock.path} className="flex flex-wrap items-center gap-2">
            <span>
              <code className="font-mono">{lock.path}</code> — {lock.class}:{" "}
              {lock.reason} ({lock.age})
            </span>
            <button
              type="button"
              onClick={() => void reopen(lock.path)}
              disabled={busy !== null}
              className="inline-flex items-center gap-1 rounded border border-red-500/40 px-1.5 py-0.5 hover:bg-red-500/20 disabled:opacity-50"
            >
              <RotateCcw className="h-3 w-3" />
              {t.app.providerPathReopen ?? "Reopen"}
            </button>
          </li>
        ))}
      </ul>
      {error ? (
        <div className="mt-1 pl-5 opacity-80" data-testid="provider-locks-error">
          {error}
        </div>
      ) : (
        <div className="mt-1 pl-5 opacity-70">
          {t.app.providerPathReopenCliHint ??
            "Terminal: hermes providers (list) — hermes providers --reopen <path>"}
        </div>
      )}
    </div>
  );
}
