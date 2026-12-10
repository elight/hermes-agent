"""Free-plan private repos: the rules-API 403 is FEATURE_UNAVAILABLE, not auth.

Repro of card t_36018e10 (elight/ops-scripts#22 et al.): GitHub Free-plan
private repos answer the branch-rules REST read with
403 "Upgrade to GitHub Pro …" even for an admin. Acceptance must skip that
source (GraphQL branchProtectionRule keeps feeding required checks), stay
fail-closed when nothing is required, and the operator-side
``hermes kanban edit --completion-contract`` must rebind a deadlocked card.
Offline throughout: gh is shimmed to a local HTTP server; the refused
endpoints replay gh's real error shape (stderr HTTP line + exit 1).
"""
import argparse
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from hermes_cli import kanban as kc
from hermes_cli import kanban_db as kb
from hermes_cli.kanban_db_connect import connect

_UPGRADE = ("HTTP 403: Upgrade to GitHub Pro or make this repository public "
            "to enable this feature. (https://api.github.com/{ep})")


class _Control:
    """Test-side dial: mutate GitHub's behaviour between completion attempts."""

    def __init__(self, state_file):
        self.state_file = state_file
        self.state = {
            "head": "a" * 40,
            "rules": "ok",           # ok | plan403 | auth403
            "checkruns": "ok",       # ok | plan403 (endpoint-scoping sabotage)
            "pr_state": "OPEN",      # OPEN | MERGED
            "merged_at": None,
            "protection": {"requiredStatusChecks": [
                {"context": "ci/gate", "app": {"databaseId": 1}}]},
            "runs": None,            # None -> default ci/gate run
            "conclusion": "success",
        }
        self.sync()

    def set(self, **kw):
        self.state.update(kw)
        self.sync()

    def sync(self):
        self.state_file.write_text(json.dumps(self.state), encoding="utf-8")


def _edit_cli(task_id, **flags):
    parser = argparse.ArgumentParser(prog="hermes", add_help=False)
    sub = parser.add_subparsers(dest="command")
    kc.build_parser(sub)
    argv = ["kanban", "edit", task_id]
    for flag, value in flags.items():
        argv += [f"--{flag.replace('_', '-')}", value]
    return kc.kanban_command(parser.parse_args(argv))


def _receipt(conn, tid):
    rows = conn.execute(
        "SELECT payload FROM task_events WHERE task_id=? AND kind='pr_acceptance' ORDER BY id",
        (tid,)).fetchall()
    return json.loads(rows[-1][0])


@pytest.fixture
def github(tmp_path, monkeypatch):
    state_file = tmp_path / "gh_state.json"
    ctl = _Control(state_file)

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            state = ctl.state
            sha = state["head"]
            if self.path == "/graphql":
                pr = {"headRefOid": sha, "baseRefName": "main", "state": state["pr_state"],
                      "baseRef": {"branchProtectionRule": state["protection"]},
                      "mergedAt": state["merged_at"],
                      "mergeCommit": {"oid": "c" * 40} if state["merged_at"] else None}
                value = {"data": {"repository": {"pullRequest": pr}}}
            elif "/check-runs" in self.path:
                runs = state["runs"] if state["runs"] is not None else [{
                    "id": 7, "name": "ci/gate", "head_sha": sha, "app": {"id": 1},
                    "status": "completed", "conclusion": state["conclusion"],
                    "html_url": "https://github.com/acme/repo/runs/7"}]
                value = [{"total_count": len(runs), "check_runs": runs}]
            elif "/statuses" in self.path:
                value = [[]]
            elif "/pulls/" in self.path:
                value = {"head": {"sha": sha}, "base": {"ref": "main"},
                         "state": "closed" if state["pr_state"] == "MERGED" else "open",
                         "merged": state["pr_state"] == "MERGED"}
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(value).encode())

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    shim = tmp_path / "bin"
    shim.mkdir()
    gh = shim / "gh"
    gh.write_text(f"#!{sys.executable}\n"
                  "import json, sys, urllib.request\n"
                  f"state = json.load(open({str(state_file)!r}))\n"
                  "ep = sys.argv[2]\n"
                  "refusal = None\n"
                  "if '/rules/branches/' in ep:\n"
                  "    if state.get('rules') == 'plan403':\n"
                  f"        refusal = {_UPGRADE!r}.format(ep=ep)\n"
                  "    elif state.get('rules') == 'auth403':\n"
                  "        refusal = 'HTTP 403: Resource not accessible by personal access token'\n"
                  "    else:\n"
                  "        print('[]')\n"
                  "        sys.exit(0)\n"
                  "if '/check-runs' in ep and state.get('checkruns') == 'plan403':\n"
                  f"    refusal = {_UPGRADE!r}.format(ep=ep)\n"
                  "if refusal:\n"
                  "    sys.stderr.write(refusal + '\\n')\n"
                  "    sys.exit(1)\n"
                  f"u = 'http://127.0.0.1:{server.server_port}/' + ep\n"
                  "print(urllib.request.urlopen(u).read().decode())\n",
                  encoding="utf-8")
    gh.chmod(0o755)
    monkeypatch.setenv("PATH", str(shim) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    kb.init_db()
    try:
        yield ctl
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.mark.platforms("linux")
def test_plan_locked_rules_403_follows_graphql_required_at_exact_head(github):
    """Free-plan shape WITH protection visible via GraphQL: the rules-403 skip
    must not change the outcome — the graphql-required check is still verified
    at the exact head, green closes, red refuses."""
    github.set(rules="plan403")
    with connect() as conn:
        tid = kb.create_task(conn, title="free-plan-green", completion_contract="acme/repo")
        assert kb.complete_task(conn, tid, result="done",
                                metadata={"published_pr": "https://github.com/acme/repo/pull/7"})
        receipt = _receipt(conn, tid)
        assert receipt["classification"] == "success"
        assert receipt["head_sha"] == "a" * 40
        assert receipt["rest_rules_source"] == "plan-locked-skipped"
        assert receipt["required"] == [{"context": "ci/gate", "app_id": 1}]
        assert receipt["checks"][0]["id"] == 7
    with connect() as conn:
        github.set(conclusion="failure")
        tid = kb.create_task(conn, title="free-plan-red", completion_contract="acme/repo")
        assert not kb.complete_task(conn, tid, result="done",
                                    metadata={"published_pr": "https://github.com/acme/repo/pull/7"})
        assert _receipt(conn, tid)["classification"] == "failure"


@pytest.mark.platforms("linux")
def test_plan_locked_zero_required_fails_closed_then_pr_merged_escape(github):
    """The repro card pattern: free-plan repo, no protection anywhere. The URL
    arm refuses fail-closed (NOT auth), the operator re-spells the contract to
    pr-merged, and the merged PR then closes the card."""
    github.set(rules="plan403", protection=None)
    with connect() as conn:
        tid = kb.create_task(conn, title="ops-scripts shape", completion_contract="acme/repo")
        assert not kb.complete_task(conn, tid, result="done",
                                    metadata={"published_pr": "https://github.com/acme/repo/pull/7"})
        receipt = _receipt(conn, tid)
        assert receipt["classification"] != "auth"
        assert "No repository-required checks" in receipt["detail"]
        assert kb.get_task(conn, tid).status != "done"

    assert _edit_cli(tid, completion_contract="pr-merged") == 0
    with connect() as conn:
        assert kb.get_task(conn, tid).completion_contract == "pr-merged"
        events = [json.loads(r[0]) for r in conn.execute(
            "SELECT payload FROM task_events WHERE task_id=? AND kind='edited'", (tid,))]
        assert {"fields": ["completion_contract"],
                "from": "https://github.com/acme/repo/pull/7", "to": "pr-merged"} in events

        github.set(pr_state="MERGED", merged_at="2026-12-07T12:00:00Z")
        assert kb.complete_task(conn, tid, result="shipped",
                                metadata={"published_pr": "https://github.com/acme/repo/pull/7"})
        assert _receipt(conn, tid)["classification"] == "merged"
        assert kb.get_task(conn, tid).status == "done"


@pytest.mark.platforms("linux")
def test_genuine_rules_403_stays_auth(github):
    """A rules refusal without the Upgrade-to-Pro body (token without admin on
    a readable repo) is still an identity problem: classification ``auth``."""
    github.set(rules="auth403")
    with connect() as conn:
        tid = kb.create_task(conn, title="token-scope", completion_contract="acme/repo")
        assert not kb.complete_task(conn, tid, result="done",
                                    metadata={"published_pr": "https://github.com/acme/repo/pull/7"})
        receipt = _receipt(conn, tid)
        assert receipt["classification"] == "auth"
        assert "credentials" in receipt["detail"]


@pytest.mark.platforms("linux")
def test_upgrade_body_on_other_endpoint_is_still_auth(github):
    """The Upgrade-to-Pro exemption is scoped to the rules endpoint: the same
    body on check-runs (never real, the guard's own boundary) stays ``auth``."""
    github.set(checkruns="plan403")
    with connect() as conn:
        tid = kb.create_task(conn, title="scoping", completion_contract="acme/repo")
        assert not kb.complete_task(conn, tid, result="done",
                                    metadata={"published_pr": "https://github.com/acme/repo/pull/7"})
        assert _receipt(conn, tid)["classification"] == "auth"


@pytest.mark.platforms("linux")
def test_contract_edit_validates_and_stays_operator_only(github):
    """A malformed spelling is refused before any write (the row keeps its
    contract); an unknown id is refused; and the escape hatch does not widen
    the worker fence — the whole edit action remains denied to children."""
    assert "edit" in kc._DELEGATED_CHILD_DENIED_ACTIONS
    with connect() as conn:
        tid = kb.create_task(conn, title="guarded", completion_contract="acme/repo")
    assert _edit_cli(tid, completion_contract="not-a-contract") != 0
    with connect() as conn:
        assert kb.get_task(conn, tid).completion_contract == "acme/repo"
    assert _edit_cli("t_missing", completion_contract="pr-merged") != 0
    assert _edit_cli(tid, completion_contract="pr-merged") == 0
    with connect() as conn:
        assert kb.get_task(conn, tid).completion_contract == "pr-merged"
        # an equal re-write is an idempotent no-op
    assert _edit_cli(tid, completion_contract="pr-merged") == 0
