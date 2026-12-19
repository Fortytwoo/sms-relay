"""Check the documented rootful Docker setup without starting Docker.

The default mode only reads project files. --exercise runs the reviewed README
preflight as root in a disposable Linux environment, using temporary paths only.
"""
import argparse
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile


ROOT = Path(__file__).resolve().parents[1]


def preflight() -> list[str]:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    section = readme.split("### 3. 启动服务", 1)[1].split("### ", 1)[0]
    snippet = re.search(r"```bash\n(.*?)\n```", section, re.S)
    if not snippet:
        raise ValueError("Missing Linux startup commands")
    command = shlex.split(snippet[1])
    if command[:4] != ["sudo", "sh", "-eu", "-c"] or command[5:] != [
        "&&", "docker", "compose", "up", "-d", "--build",
    ]:
        raise ValueError("Expected the data-directory preflight to gate Compose startup")
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    compose = (ROOT / "compose.yaml").read_text(encoding="utf-8")
    if ("USER 10001:10001" not in dockerfile or "./data:/data" not in compose
            or "SMS_RELAY_DB_PATH: /data/sms-relay.db" not in compose):
        raise ValueError("Update the bootstrap check for the current UID and bind mount")
    required = ("test ! -L ./data", "mkdir -m 0700", "chown 10001:10001",
                "setpriv --reuid=10001 --regid=10001 --clear-groups")
    if not all(item in command[4] for item in required):
        raise ValueError("Data directory or container identity checks are missing")
    return command[1:5]  # Omit sudo and the entire Compose command.


def exercise(command: list[str]) -> None:
    if sys.platform != "linux" or os.geteuid() != 0:
        raise SystemExit("--exercise requires root in an isolated Linux environment")
    if not __debug__:
        raise SystemExit("Run without -O to enable all checks")
    with tempfile.TemporaryDirectory() as temp:
        project = Path(temp)
        project.chmod(0o711)
        data = project / "data"
        subprocess.run(command, cwd=project, check=True)
        info = data.stat()
        assert info.st_uid == info.st_gid == 10001 and info.st_mode & 0o777 == 0o700
        subprocess.run([
            "setpriv", "--reuid=10001", "--regid=10001", "--clear-groups",
            "python3", "-I", "-B", "-c",
            "import sqlite3\n"
            "db = sqlite3.connect('data/probe.db')\n"
            "assert db.execute('PRAGMA journal_mode=WAL').fetchone()[0] == 'wal'\n"
            "db.execute('CREATE TABLE probe(id INTEGER PRIMARY KEY)')\n"
            "db.commit()\n"
            "db.close()\n",
        ], cwd=project, check=True)
        project.chmod(0o700)
        # The daemon mounts the data directory, not the project parent.
        subprocess.run(command, cwd=project, check=True)
    with tempfile.TemporaryDirectory() as temp:
        project = Path(temp)
        target = project / "existing"
        target.mkdir()
        target.chmod(0o777)
        data = project / "data"
        data.symlink_to(target)
        if subprocess.run(command, cwd=project).returncode == 0:
            raise AssertionError("Preflight accepted a symlink")
        assert not list(target.iterdir()) and target.stat().st_uid == 0
        data.unlink()
        data.mkdir(mode=0o700)
        marker = data / "existing"
        marker.write_bytes(b"fixture")
        if subprocess.run(command, cwd=project).returncode == 0:
            raise AssertionError("Preflight accepted a root-only directory")
        assert data.stat().st_uid == 0 and marker.read_bytes() == b"fixture"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--exercise", action="store_true", help="also exercise the preflight on Linux")
    args = parser.parse_args()
    setup = preflight()
    print("Static Docker UID, bind mount and README preflight checks passed.")
    if args.exercise:
        exercise(setup)
        print("Linux SQLite WAL, private parent, symlink and existing directory checks passed.")
