"""Command-line interface preserving the original t3-maintenance commands."""

from __future__ import annotations

import argparse
import json
import sys

from . import __version__, adoption, config, engine, reporting
from .docker import DockerSession
from .registry import Registry
from .t3state import load_t3_snapshot
from .util import MaintenanceError


def _print(payload) -> None:
    print(json.dumps(payload, indent=2, sort_keys=True))


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="t3-maintenance")
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status")
    sub.add_parser("audit")
    sub.add_parser("monitor")
    sub.add_parser("version")
    sub.add_parser("resources")
    cleanup_parser = sub.add_parser("cleanup")
    cleanup_parser.add_argument("--dry-run", action="store_true")
    cleanup_parser.add_argument(
        "--force",
        action="store_true",
        help="ignore disk-pressure thresholds; resource safety checks still apply",
    )
    cleanup_parser.add_argument(
        "--automatic",
        action="store_true",
        help="run only configured automatic stages",
    )
    adopt_parser = sub.add_parser("adopt")
    adopt_parser.add_argument("--dry-run", action="store_true")
    adopt_parser.add_argument("--apply", action="store_true")
    adopt_parser.add_argument(
        "--kind", choices=sorted(adoption.KINDS), help="Docker resource kind"
    )
    adopt_parser.add_argument("--name", help="exact live resource name")
    adopt_parser.add_argument(
        "--id", dest="resource_id", help="exact immutable resource id"
    )
    adopt_parser.add_argument("--task-id", help="T3 task id that owns the resource")
    adopt_parser.add_argument("--role", default="test", help="resource role")
    return parser


def main(argv=None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "version":
            print(__version__)
            return 0
        cfg = config.load_config()
        if args.command == "status":
            _print(engine.status_report(cfg))
            return 0
        if args.command == "audit":
            report = engine.audit_report(cfg)
            _print(report)
            inventory = report["docker"].get("inventory") or {}
            return 0 if inventory.get("ok", False) else 1
        if args.command == "monitor":
            return engine.monitor(cfg)
        if args.command == "resources":
            _print(engine.resources_report(cfg))
            return 0
        if args.command == "cleanup":
            report = engine.cleanup(
                cfg,
                dry_run=args.dry_run,
                automatic=args.automatic,
                force=args.force,
            )
            _print(report)
            if report.get("result") in {"ok", "dry-run", "skipped", "disabled"}:
                return 0
            return 1
        if args.command == "adopt":
            if args.dry_run and args.apply:
                raise MaintenanceError("--dry-run and --apply are mutually exclusive")
            reference = args.name or args.resource_id
            apply = bool(args.apply)
            if reference is None:
                _print(
                    {
                        "result": "inventory-only",
                        "note": (
                            "adoption requires --kind and an exact --name or --id, "
                            "plus --task-id; nothing was changed"
                        ),
                        "resources": engine.resources_report(cfg),
                    }
                )
                return 0
            if not args.kind or not args.task_id:
                raise MaintenanceError(
                    "adoption requires --kind, an exact --name or --id, and --task-id"
                )
            session = DockerSession(cfg)
            session.verify()
            registry = Registry.load()
            snapshot = load_t3_snapshot(cfg=cfg)
            if apply:
                handle = reporting.acquire_lock()
                try:
                    result = adoption.adopt(
                        args.kind,
                        reference,
                        args.task_id,
                        args.role,
                        cfg,
                        registry,
                        session,
                        snapshot,
                        apply=True,
                    )
                finally:
                    reporting.close_lock(handle)
            else:
                result = adoption.adopt(
                    args.kind,
                    reference,
                    args.task_id,
                    args.role,
                    cfg,
                    registry,
                    session,
                    snapshot,
                    apply=False,
                )
            _print(result)
            return 0
    except MaintenanceError as exc:
        print(f"t3-maintenance: {exc}", file=sys.stderr)
        return 2
    return 0
