"""Run the test suite in a disposable, loopback-only PostgreSQL cluster on Windows.

Does not connect to, stop, or modify an existing PostgreSQL service/database.
"""
import os
from pathlib import Path
import socket
import shutil
import subprocess
import sys
import tempfile


def main():
    binaries = Path(os.environ.get("TEST_POSTGRES_BIN", "C:/Program Files/PostgreSQL/18/bin"))
    if not (binaries / "initdb.exe").is_file():
        raise SystemExit("Set TEST_POSTGRES_BIN to your PostgreSQL bin directory")
    temp_root = Path(tempfile.gettempdir()).resolve()
    root = Path(tempfile.mkdtemp(prefix="zaruka-pg-test-")).resolve()
    if root.parent != temp_root or not root.name.startswith("zaruka-pg-test-"):
        raise SystemExit("Unexpected temporary directory")
    data = root / "data"
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    started = False
    try:
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        init = subprocess.run([str(binaries / "initdb.exe"), "-D", str(data), "-U", "lead_test", "-A", "trust", "--encoding=UTF8", "--no-locale"],
                              capture_output=True, timeout=40, creationflags=flags)
        if init.returncode:
            raise SystemExit("Disposable PostgreSQL initialization failed; no existing DB accessed")
        # Do not pipe handles into the daemon: on Windows inherited capture
        # pipes can keep communicate() waiting after pg_ctl exits.
        start = subprocess.run([str(binaries / "pg_ctl.exe"), "-D", str(data), "-l", str(root / "server.log"),
            "-o", f"-h 127.0.0.1 -p {port}", "-w", "start"], stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, timeout=30, creationflags=flags)
        if start.returncode:
            raise SystemExit("Disposable PostgreSQL start failed; no existing DB accessed")
        started = True
        env = os.environ.copy()
        env["TEST_DATABASE_URL"] = f"postgresql+psycopg://lead_test@127.0.0.1:{port}/postgres"
        result = subprocess.run([sys.executable, "-m", "unittest", "discover", "-v"], env=env,
                                capture_output=True, timeout=120, creationflags=flags)
        print(result.stdout.decode("utf-8", errors="replace").replace("\r\n", "\n"), end="")
        print(result.stderr.decode("utf-8", errors="replace").replace("\r\n", "\n"), end="")
        code = result.returncode
    finally:
        if started:
            stopped = subprocess.run([str(binaries / "pg_ctl.exe"), "-D", str(data), "-m", "immediate", "-w", "stop"],
                                    capture_output=True, timeout=30, creationflags=flags)
            if stopped.returncode:
                raise SystemExit("Test server stop failed; temporary cluster preserved")
        # root was resolved and verified beneath temp_root before initialization.
        shutil.rmtree(root)
    raise SystemExit(code)


if __name__ == "__main__":
    main()
