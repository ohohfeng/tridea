"""Start local development services; stop only the children started here."""
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys

ROOT = Path(__file__).resolve().parent

def main():
    for port in (8010, 3001):
        with socket.socket() as probe:
            if probe.connect_ex(("127.0.0.1", port)) == 0:
                raise SystemExit(f"Port {port} is already in use; stop that instance explicitly.")
    npm = shutil.which("npm.cmd" if os.name == "nt" else "npm")
    if not npm:
        raise SystemExit("npm is required; install project dependencies before starting.")
    backend = [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", "8010", "--reload"]
    if (ROOT / ".env").is_file():
        backend.extend(["--env-file", str(ROOT / ".env")])
    children=[]
    try:
        children.append(subprocess.Popen(backend, cwd=ROOT / "backend"))
        children.append(subprocess.Popen([npm, "run", "dev"], cwd=ROOT / "frontend"))
        print("Backend http://127.0.0.1:8010 | Frontend http://127.0.0.1:3001")
        children[0].wait()
    except KeyboardInterrupt:
        pass
    finally:
        for child in children:
            if child.poll() is None:
                child.terminate()
        for child in children:
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()

if __name__ == "__main__":
    main()
