"""Start the local workspace or run a one-off collection."""

import argparse
import logging
from tempfile import TemporaryDirectory
from threading import Event, Thread

from .activity import scan_runs_with_state
from .operations import schedule_backups
from .pipeline import Scanner
from .store import Store
from .web import create_app


def main(argv=None):
    parser = argparse.ArgumentParser(prog="jobdesk", description="Local job application workspace")
    commands = parser.add_subparsers(dest="command")
    serve = commands.add_parser("serve", help="Start the loopback web service and scheduler")
    serve.add_argument("--port", type=int, default=8000)
    demo = commands.add_parser("demo", help="Explore a temporary workspace with fictional data")
    demo.add_argument("--port", type=int, default=8001)
    commands.add_parser("scan", help="Resume an interrupted scan or run one using saved preferences")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    if args.command == "demo":
        from .demo import create_demo_app

        with TemporaryDirectory(prefix="jobdesk-demo-") as directory:
            app = create_demo_app(directory)
            app.run(host="127.0.0.1", port=args.port, debug=False, use_reloader=False)
        return 0

    store = Store()
    scanner = Scanner(store)
    if args.command == "scan":
        scan_id, started = scanner.scan("cli")
        if not started:
            print(f"Scan {scan_id} is already running." if scan_id else "A scan is starting.")
            return 0
        run = scan_runs_with_state(store, limit=1, scan_id=scan_id)[0]
        print(f"Scan {scan_id}: {run['status']}")
        for source in run["sources"]:
            detail = f" {source['detail']}" if source["detail"] else ""
            print(f"{source['source']}: {source['scope']}, {source['returned']} listings, {source['eligible']} matches.{detail}")
        if run["detail"]:
            print(run["detail"])
        return int(run["status"] not in {"complete", "partial"})

    app = create_app(store, scanner)
    stop = Event()
    scheduler = Thread(target=scanner.schedule, args=(stop,), name="jobdesk-scheduler", daemon=True)
    backup_scheduler = Thread(target=schedule_backups, args=(store, stop), name="jobdesk-backup", daemon=True)
    scheduler.start()
    backup_scheduler.start()
    try:
        app.run(host="127.0.0.1", port=getattr(args, "port", 8000), debug=False, use_reloader=False)
    finally:
        stop.set()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
