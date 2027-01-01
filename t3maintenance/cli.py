"""Command-line interface preserving the original t3-maintenance commands."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from . import (
    __version__,
    adoption,
    config,
    engine,
    provenance,
    reporting,
    resources,
    taskdocker,
    workspaces,
)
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
    sub.add_parser("collect-docker-events")
    sub.add_parser("version")
    sub.add_parser("resources")
    sub.add_parser("attribution")
    lifecycle_parser = sub.add_parser(
        "lifecycle", help="reclaim reproducible files of finished tasks"
    )
    lifecycle_parser.add_argument(
        "--apply", action="store_true", help="run enabled stages; default is a preview"
    )
    restore_parser = sub.add_parser(
        "restore", help="reinstall dependencies removed from a workspace"
    )
    restore_parser.add_argument("workspace")
    restore_parser.add_argument(
        "--apply", action="store_true", help="run the commands; default is a preview"
    )
    docker_parser = sub.add_parser(
        "docker", help="show whose each Docker resource is and what happens to it"
    )
    choice = docker_parser.add_mutually_exclusive_group()
    name = "KIND:NAME, project:NAME or task:ID"
    choice.add_argument(
        "--approve", nargs="+", metavar="NAME", help=f"let it go: {name}"
    )
    choice.add_argument("--keep", nargs="+", metavar="NAME", help="mark it persistent")
    choice.add_argument("--unkeep", nargs="+", metavar="NAME", help="undo --keep")
    choice.add_argument(
        "--removed", nargs="?", const="", metavar="TASK", help="list what was removed"
    )
    docker_parser.add_argument("--reason", default="", help="why it is kept")
    docker_parser.add_argument(
        "--apply", action="store_true", help="store the choice; default is a preview"
    )
    stages_parser = sub.add_parser(
        "stages", help="show or change which stages run automatically"
    )
    stages_parser.add_argument("--enable", action="append", default=[], metavar="STAGE")
    stages_parser.add_argument(
        "--disable", action="append", default=[], metavar="STAGE"
    )
    stages_parser.add_argument(
        "--apply", action="store_true", help="write the change; default is a preview"
    )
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
    adopt_parser.add_argument(
        "--role",
        default="test",
        help="resource role; existing ownership labels take precedence",
    )
    release_parser = sub.add_parser("release")
    release_parser.add_argument("--dry-run", action="store_true")
    release_parser.add_argument("--apply", action="store_true")
    release_parser.add_argument("--revoke", help="release id to revoke")
    release_parser.add_argument(
        "--kind", choices=sorted(adoption.KINDS), help="Docker resource kind"
    )
    release_parser.add_argument("--name", help="exact live resource name")
    release_parser.add_argument(
        "--id", dest="resource_id", help="exact immutable resource id"
    )
    release_parser.add_argument("--task-id", help="T3 task id that owns the resource")
    release_parser.add_argument(
        "--reason", default="", help="audited reason for releasing the resource"
    )
    release_parser.add_argument(
        "--by", default="operator", help="audited operator identity"
    )
    return parser


# These can read or write a lot. They run under the limits the service has.
CONFINED_COMMANDS = {"audit", "cleanup", "docker", "lifecycle", "monitor", "restore"}


def _locked_release(args, cfg) -> dict:
    with reporting.maintenance_lock():
        registry = Registry.load()
        if args.revoke:
            result = adoption.revoke(
                args.revoke,
                registry,
                apply=bool(args.apply),
                actor=args.by,
            )
        else:
            reference = args.name or args.resource_id
            if reference is None or not args.kind or not args.task_id:
                raise MaintenanceError(
                    "release requires --kind, an exact --name or --id, --task-id "
                    "and --reason (or --revoke RELEASE_ID)"
                )
            if not args.reason.strip():
                raise MaintenanceError("release requires a non-empty --reason")
            session = DockerSession(cfg)
            session.verify()
            snapshot = load_t3_snapshot(cfg=cfg)
            result = adoption.release(
                args.kind,
                reference,
                args.task_id,
                args.reason,
                cfg,
                registry,
                session,
                snapshot,
                apply=bool(args.apply),
                actor=args.by,
            )
        return result


def main(argv=None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "version":
            print(__version__)
            return 0
        if args.command == "attribution":
            try:
                prefix = config.load_config()["ownership"]["label_prefix"]
            except (MaintenanceError, OSError):
                prefix = provenance.DEFAULT_PREFIX
            _print(provenance.provenance_summary(prefix))
            return 0
        cfg = config.load_config()
        if args.command in CONFINED_COMMANDS and argv is None:
            resources.confine(
                cfg, [sys.executable, os.path.abspath(sys.argv[0]), *sys.argv[1:]]
            )
            resources.handle_stop_signals()
        if args.command == "docker":
            action = next(
                (name for name in ("approve", "keep", "unkeep") if getattr(args, name)),
                None,
            )
            if args.apply and not action:
                raise MaintenanceError("--apply needs --approve, --keep or --unkeep")
            if args.removed is not None:
                _print(taskdocker.removed(args.removed or None))
                return 0
            with reporting.maintenance_lock():
                if action:
                    names = getattr(args, action)
                    report = taskdocker.choose(
                        cfg, action, names, args.reason, apply=args.apply
                    )
                else:
                    report = taskdocker.sweep(cfg, apply=False)
            _print(report)
            return 0
        if args.command == "status":
            with reporting.maintenance_lock():
                _print(engine.status_report(cfg))
            return 0
        if args.command == "audit":
            with reporting.maintenance_lock():
                report = engine.audit_report(cfg)
            _print(report)
            inventory = report["docker"].get("inventory") or {}
            return 0 if inventory.get("ok", False) else 1
        if args.command == "stages":
            if args.enable or args.disable:
                with reporting.maintenance_lock():
                    _print(
                        config.set_automatic_stages(
                            args.enable, args.disable, apply=args.apply
                        )
                    )
            else:
                _print(
                    {
                        key: cfg[key]
                        for key in (
                            "host_mode",
                            "automatic_cleanup",
                            "lifecycle_dry_run",
                            "automatic_stages",
                        )
                    }
                )
            return 0
        if args.command == "lifecycle":
            if args.apply and not engine.lifecycle_enabled(cfg):
                raise MaintenanceError(
                    "lifecycle stages need dedicated mode, automatic_cleanup, "
                    "lifecycle_dry_run off and an enabled stage"
                )
            with reporting.maintenance_lock():
                report = engine.lifecycle_sweep(cfg, apply=args.apply)
            _print(report)
            return 1 if report["errors"] else 0
        if args.command == "restore":
            with reporting.maintenance_lock():
                if args.apply and (reason := resources.shortage(cfg)):
                    raise MaintenanceError(f"restore must wait: {reason}")
                report = workspaces.restore(Path(args.workspace), apply=args.apply)
            _print(report)
            return 0 if report["ok"] else 1
        if args.command == "collect-docker-events":
            from .event_history import collect_forever

            collect_forever()
        if args.command == "monitor":
            return engine.monitor(cfg)
        if args.command == "resources":
            with reporting.maintenance_lock():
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
            if not report.get("reporting_errors") and report.get("result") in {
                "ok",
                "dry-run",
                "skipped",
                "disabled",
            }:
                return 0
            return 1
        if args.command == "adopt":
            if args.dry_run and args.apply:
                raise MaintenanceError("--dry-run and --apply are mutually exclusive")
            reference = args.name or args.resource_id
            apply = bool(args.apply)
            if reference is None:
                with reporting.maintenance_lock():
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
            with reporting.maintenance_lock():
                session = DockerSession(cfg)
                session.verify()
                registry = Registry.load()
                snapshot = load_t3_snapshot(cfg=cfg)
                result = adoption.adopt(
                    args.kind,
                    reference,
                    args.task_id,
                    args.role,
                    cfg,
                    registry,
                    session,
                    snapshot,
                    apply=apply,
                )
            _print(result)
            return 0
        if args.command == "release":
            if args.dry_run and args.apply:
                raise MaintenanceError("--dry-run and --apply are mutually exclusive")
            _print(_locked_release(args, cfg))
            return 0
    except MaintenanceError as exc:
        print(f"t3-maintenance: {exc}", file=sys.stderr)
        return 2
    return 0
