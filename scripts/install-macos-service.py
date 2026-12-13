"""Install or update the personal Jobdesk launch agent from this checkout."""

import argparse
from contextlib import closing
from http.client import HTTPConnection, HTTPException
import os
from pathlib import Path
import plistlib
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import time


def seed_database(source, destination):
    if source.is_file() and not destination.exists():
        fd = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
        os.close(fd)
        try:
            with closing(sqlite3.connect(source)) as source_db, closing(sqlite3.connect(destination)) as destination_db:
                source_db.backup(destination_db)
        except Exception:
            destination.unlink(missing_ok=True)
            raise


def service_loaded(label):
    return subprocess.run(
        ["launchctl", "print", label], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    ).returncode == 0


def unload_service(label):
    subprocess.run(["launchctl", "bootout", label], check=True)
    # launchd can keep the old registration visible briefly after bootout returns.
    deadline = time.monotonic() + 5
    while service_loaded(label):
        if time.monotonic() >= deadline:
            raise RuntimeError(f"launchd did not unload {label}.")
        time.sleep(0.10)


def check_health(port):
    for _ in range(25):
        with closing(HTTPConnection("127.0.0.1", port, timeout=1)) as http:
            try:
                http.request("GET", "/scans/latest")
                if http.getresponse().status == 200:
                    return
            except (OSError, HTTPException):
                pass
        time.sleep(0.2)
    raise RuntimeError(f"Jobdesk did not start on port {port}. Check the local service log.")


def main():
    if sys.platform != "darwin":
        raise SystemExit("This installer is for macOS.")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    if not 1024 <= args.port <= 65535:
        parser.error("Choose a port between 1024 and 65535.")

    project = Path(__file__).resolve().parent.parent
    runtime = Path.home() / "Library/Application Support/Jobdesk"
    data = runtime / "data"
    venv = runtime / "venv"
    launch_dir = Path.home() / "Library/LaunchAgents"
    launch_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    agent = launch_dir / "local.jobdesk.plist"
    domain = f"gui/{os.getuid()}"
    label = f"{domain}/local.jobdesk"
    previous = {}
    if agent.exists():
        previous = plistlib.loads(agent.read_bytes())
        if previous.get("WorkingDirectory") not in {str(project), str(runtime)}:
            raise SystemExit(f"A different Jobdesk service uses {agent}.")

    runtime.mkdir(mode=0o700, parents=True, exist_ok=True)
    data.mkdir(mode=0o700, exist_ok=True)
    environment = os.environ | {"UV_PROJECT_ENVIRONMENT": str(venv)}
    environment.pop("VIRTUAL_ENV", None)
    subprocess.run(["uv", "sync", "--locked"], cwd=project, env=environment, check=True)
    seed_database(project / ".jobdesk/workspace.sqlite3", data / "workspace.sqlite3")
    service_env = dict(previous.get("EnvironmentVariables", {}))
    for name in ("OLLAMA_HOST", "OLLAMA_MODEL", "OLLAMA_FALLBACK_MODEL", "ADZUNA_APP_ID", "ADZUNA_APP_KEY"):
        if name in os.environ:
            service_env[name] = os.environ[name]
    service_env["JOBDESK_DATA_DIR"] = str(data)
    definition = {
        "Label": "local.jobdesk",
        "ProgramArguments": [str(venv / "bin/python"), "-m", "jobdesk", "serve", "--port", str(args.port)],
        "WorkingDirectory": str(runtime),
        "EnvironmentVariables": service_env,
        "RunAtLoad": True,
        "KeepAlive": True,
        "StandardOutPath": str(data / "service.log"),
        "StandardErrorPath": str(data / "service.log"),
    }
    app_path = runtime / "jobdesk"
    with TemporaryDirectory(prefix=".install-", dir=runtime) as scratch:
        staging = Path(scratch)
        new_app = staging / "new-jobdesk"
        old_app = staging / "old-jobdesk"
        new_agent = staging / "new.plist"
        old_agent = staging / "old.plist"
        shutil.copytree(project / "jobdesk", new_app, ignore=shutil.ignore_patterns("__pycache__"))
        new_agent.write_bytes(plistlib.dumps(definition))
        new_agent.chmod(0o600)
        if agent.exists():
            shutil.copy2(agent, old_agent)

        loaded = service_loaded(label)
        if loaded:
            unload_service(label)
        app_replaced = False
        agent_replaced = False
        try:
            if app_path.exists():
                app_path.rename(old_app)
            new_app.rename(app_path)
            app_replaced = True
            new_agent.replace(agent)
            agent_replaced = True
            subprocess.run(["launchctl", "bootstrap", domain, str(agent)], check=True)
            check_health(args.port)
        except BaseException:
            if agent_replaced and service_loaded(label):
                unload_service(label)
            if app_replaced:
                app_path.rename(new_app)
            if old_app.exists():
                old_app.rename(app_path)
            if old_agent.exists():
                old_agent.replace(agent)
            elif agent_replaced:
                agent.unlink()
            if loaded and agent.exists():
                subprocess.run(["launchctl", "bootstrap", domain, str(agent)], check=True)
            raise
    print(f"Jobdesk is registered at http://127.0.0.1:{args.port}")
    print(f"Workspace data and logs are in {data}")


if __name__ == "__main__":
    main()
