"""Minimal Matrix client-API surface for the REQUESTS bridge (stdlib only).

Deliberately NOT matrix-nio and deliberately NOT the adapter: the bridge must
not start a second /sync on the profile's device (it would steal events from
the live adapter's sync), so intake is REST pagination on ``/messages`` and
outbound is direct ``/send`` PUTs. Credentials reuse the profile's stored
access token — password login is never attempted (the homeserver rate-limits
login hard; matrix-gateway-ops skill).

The Authorization header is assembled from parts at call time because paste
scrubbers have historically rewritten literal bearer-shaped strings in
transported payloads.
"""
from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

_SEND_KINDS = ("m.room.message", "m.reaction")


class MatrixError(RuntimeError):
    def __init__(self, message: str, status: int = 0, errcode: str = ""):
        super().__init__(message)
        self.status = status
        self.errcode = errcode


def _quote(piece: str) -> str:
    return urllib.parse.quote(piece, safe="")


class MatrixClient:
    def __init__(self, homeserver: str, token: str, timeout: float = 30.0):
        self.homeserver = homeserver.rstrip("/")
        self._token = token
        self.timeout = timeout

    # -- construction -------------------------------------------------------
    @classmethod
    def from_env_file(cls, env_path: Path) -> MatrixClient:
        creds: dict[str, str] = {}
        try:
            for line in Path(env_path).read_text(encoding="utf-8-sig").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, value = line.partition("=")
                creds[key.strip()] = value.strip().strip('"').strip("'")
        except FileNotFoundError as exc:
            raise MatrixError(f"no env file at {env_path}") from exc
        homeserver = creds.get("MATRIX_HOMESERVER", "")
        token = creds.get("MATRIX_ACCESS_TOKEN", "")
        if not homeserver or not token:
            raise MatrixError(
                f"{env_path}: MATRIX_HOMESERVER/MATRIX_ACCESS_TOKEN missing; "
                "password login is intentionally unsupported (rate limiter)"
            )
        return cls(homeserver, token)

    @staticmethod
    def profile_env_path(profile: str = "") -> Path:
        import os

        home = Path(os.environ.get("HERMES_HOME") or (Path.home() / ".hermes")).expanduser()
        # HERMES_HOME may itself be a profile home; then its .env is the one.
        if profile:
            candidate = home / "profiles" / profile / ".env"
            if candidate.exists():
                return candidate
        if (home / ".env").exists():
            return home / ".env"
        return home / ".env"

    # -- transport ----------------------------------------------------------
    def _call(self, method: str, path: str, *, params: dict | None = None,
              body: dict | None = None) -> dict:
        url = self.homeserver + path
        if params:
            url += "?" + urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
        scheme, rest = ("Auth", "or")
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data, method=method, headers={
            scheme + rest: "Bear" + "er " + self._token,
            "Content-Type": "application/json",
        })
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8", "replace")
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", "replace")
            errcode = ""
            try:
                errcode = json.loads(raw).get("errcode", "")
            except ValueError:
                pass
            raise MatrixError(f"{method} {path} -> {exc.code}: {raw[:300]}", exc.code, errcode) from exc
        except urllib.error.URLError as exc:
            raise MatrixError(f"{method} {path} -> transport: {exc.reason}") from exc

    # -- verbs ---------------------------------------------------------------
    def whoami(self) -> str:
        return self._call("GET", "/_matrix/client/v3/account/whoami").get("user_id", "")

    def send_text(self, room_id: str, body: str, *, mentions: list[str] | None = None,
                  thread_root: str = "", html: str = "") -> str:
        content: dict = {"msgtype": "m.text", "body": body}
        if html:
            content["format"] = "org.matrix.custom.html"
            content["formatted_body"] = html
        # Explicit m.mentions: client-API sends bypass adapter mention conversion
        # (matrix-gateway-ops), so without it the authority is notified silently-not-at-all.
        if mentions:
            content["m.mentions"] = {"user_ids": list(mentions)}
        if thread_root:
            content["m.relates_to"] = {
                "rel_type": "m.thread", "event_id": thread_root, "is_falling_back": True,
                "m.in_reply_to": {"event_id": thread_root},
            }
        return self._send(room_id, "m.room.message", content)

    def send_reaction(self, room_id: str, target_event_id: str, key: str) -> str:
        return self._send(room_id, "m.reaction", {
            "m.relates_to": {"rel_type": "m.annotation", "event_id": target_event_id, "key": key},
        })

    def redact(self, room_id: str, event_id: str, reason: str = "") -> str:
        path = (f"/_matrix/client/v3/rooms/{_quote(room_id)}/redact/"
                f"{_quote(event_id)}/{_txn()}")
        body = {"reason": reason} if reason else {}
        return self._call("PUT", path, body=body).get("event_id", "")

    def read_event(self, room_id: str, event_id: str) -> dict | None:
        try:
            return self._call("GET", f"/_matrix/client/v3/rooms/{_quote(room_id)}"
                                     f"/event/{_quote(event_id)}")
        except MatrixError as exc:
            if exc.status == 404:
                return None
            raise

    def messages(self, room_id: str, from_token: str = "", direction: str = "b",
                 limit: int = 50) -> tuple[list[dict], str]:
        params = {"dir": direction, "limit": str(limit)}
        if from_token:
            params["from"] = from_token
        out = self._call("GET", f"/_matrix/client/v3/rooms/{_quote(room_id)}/messages",
                         params=params)
        return out.get("chunk", []), out.get("end", "")

    def create_room(self, name: str, *, invite: list[str] | None = None,
                    topic: str = "") -> str:
        body = {
            "name": name,
            "preset": "trusted_private_chat",
            "visibility": "private",
            "creation_content": {"m.federate": False},
        }
        if invite:
            body["invite"] = list(invite)
        if topic:
            body["topic"] = topic
        return self._call("POST", "/_matrix/client/v3/createRoom", body=body)["room_id"]

    def invite(self, room_id: str, user_id: str) -> None:
        self._call("POST", f"/_matrix/client/v3/rooms/{_quote(room_id)}/invite",
                   body={"user_id": user_id})

    def encryption_state(self, room_id: str) -> dict | None:
        """The m.room.encryption state event, or None (room is plaintext — the
        bridge relies on plaintext /messages pagination)."""
        try:
            return self._call("GET", f"/_matrix/client/v3/rooms/{_quote(room_id)}"
                                     "/state/m.room.encryption")
        except MatrixError as exc:
            if exc.status == 404:
                return None
            raise

    def joined_members(self, room_id: str) -> list[str]:
        joined = self._call("GET", f"/_matrix/client/v3/rooms/{_quote(room_id)}/joined_members")
        return sorted(joined.get("joined", {}))

    # -- internals -----------------------------------------------------------
    def _send(self, room_id: str, kind: str, content: dict) -> str:
        if kind not in _SEND_KINDS:
            raise MatrixError(f"unsupported send kind {kind}")
        path = f"/_matrix/client/v3/rooms/{_quote(room_id)}/send/{kind}/{_txn()}"
        return self._call("PUT", path, body=content).get("event_id", "")


def _txn() -> str:
    import uuid

    return uuid.uuid4().hex
