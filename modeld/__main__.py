"""CLI entry point: ``python -m modeld`` (installed as hermes-modeld).

Config comes from the environment (see modeld/config.py); the flags exist
for tests and smoke runs. No gateway, no hermes_cli, no httpx: boot cost is
the product here.
"""

import argparse
import logging
import os
import sys

from modeld import __version__
from modeld.config import DEFAULT_LISTEN_URL, listen_host_port, parse_upstreams
from modeld.daemon import ModeldDaemon


def build_parser():
    parser = argparse.ArgumentParser(
        prog="hermes-modeld",
        description=(
            "Warm-RAM model-list daemon: polls each upstream's /v1/models "
            "with conditional GETs and serves the last good list with "
            "ETag/304 semantics."
        ),
    )
    parser.add_argument(
        "--version", action="version", version=f"hermes-modeld {__version__}"
    )
    parser.add_argument(
        "--url",
        default=None,
        help="listen URL (default $HERMES_MODELD_URL "
        f"or {DEFAULT_LISTEN_URL}); bind stays loopback",
    )
    parser.add_argument(
        "--upstream",
        action="append",
        default=[],
        metavar="SLUG=BASE_URL",
        help="upstream to poll; repeatable, merges with $HERMES_MODELD_UPSTREAMS",
    )
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=None,
        help="seconds between polls per upstream (default $HERMES_MODELD_POLL_S or 2)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=None,
        help="per-request fetch timeout in seconds (default 5)",
    )
    parser.add_argument(
        "--max-backoff",
        type=float,
        default=None,
        help="cap for exponential backoff during upstream outage "
        "(default $HERMES_MODELD_MAX_BACKOFF_S or 30)",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="poll every upstream once, print the result, exit "
        "(smoke check; exit code 1 if any upstream failed)",
    )
    parser.add_argument("--verbose", action="store_true", help="debug logging")
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s modeld %(levelname)s %(message)s",
        stream=sys.stderr,
    )
    # health: allow HX002 -- systemd ExecStart handoff read at boot; the stdlib-only daemon never loads config.yaml.
    env_upstreams = os.environ.get("HERMES_MODELD_UPSTREAMS", "")
    cli_upstreams = ",".join(args.upstream)
    merged = ",".join(part for part in (env_upstreams, cli_upstreams) if part.strip())
    try:
        upstreams = parse_upstreams(merged)
        # health: allow HX002 -- systemd ExecStart handoff read at boot; the stdlib-only daemon never loads config.yaml.
        env_url = os.environ.get("HERMES_MODELD_URL")
        listen_url = args.url or env_url or DEFAULT_LISTEN_URL
        host, port = listen_host_port(listen_url)
    except ValueError as exc:
        print(f"hermes-modeld: config error: {exc}", file=sys.stderr)
        return 2

    def env_float(name, default):
        # health: allow HX002 -- HERMES_MODELD_{POLL_S,MAX_BACKOFF_S,TIMEOUT_S} are systemd
        # unit handoffs read at boot; modeld is stdlib-only and never loads config.yaml.
        raw = os.environ.get(name)
        if not raw:
            return default
        try:
            value = float(raw)
        except ValueError:
            print(
                f"hermes-modeld: config error: {name}={raw!r} is not a number",
                file=sys.stderr,
            )
            raise SystemExit(2)
        return value

    poll_interval = args.poll_interval
    if poll_interval is None:
        poll_interval = env_float("HERMES_MODELD_POLL_S", 2.0)
    max_backoff = args.max_backoff
    if max_backoff is None:
        max_backoff = env_float("HERMES_MODELD_MAX_BACKOFF_S", 30.0)
    timeout = (
        args.timeout
        if args.timeout is not None
        else env_float("HERMES_MODELD_TIMEOUT_S", 5.0)
    )

    daemon = ModeldDaemon(
        upstreams,
        host=host,
        # --once is the runbook smoke: it must work WHILE a real unit owns
        # the configured port, so it binds ephemeral and never EADDRINUSEs
        # (review M4).
        port=0 if args.once else port,
        poll_interval=poll_interval,
        max_backoff=max_backoff,
        fetch_timeout=timeout,
    )

    if args.once:
        try:
            failures = daemon.run_once()
        finally:
            daemon.close()
        for slug in daemon.store.slugs():
            row = daemon.store.get(slug).snapshot()
            print(
                f"{slug}: ok={row['upstream_ok']} etag={row['etag']} "
                f"last_updated={row['last_updated']}"
            )
        return 1 if failures else 0

    daemon.start()
    daemon.wait()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
