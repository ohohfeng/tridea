import os
import subprocess
import sys
import tempfile
from pathlib import Path
from _subproc_harness import MARKER_CLI, assert_cli_ok  # noqa: E402

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable


def run_path_probe(env_updates: dict[str, str | None]) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    for name, value in env_updates.items():
        if value is None:
            env.pop(name, None)
        else:
            env[name] = value
    env["PYTHONPATH"] = str(BACKEND_ROOT)
    return subprocess.run(
        [
            PYTHON,
            "-c",
            "from app.config import settings\n"
            "from app.database import DB_PATH\n"
            "print(DB_PATH)\n"
            "print(settings.DOCS_OUTPUT_DIR)\n"
            "print('__CLI_DONE__')",
        ],
        cwd=BACKEND_ROOT,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )


def test_windows_default_paths_share_local_app_data_without_creating_database():
    with tempfile.TemporaryDirectory() as tmp:
        local_app_data = Path(tmp) / "Local App Data"
        data_dir = local_app_data / "Tridea"
        db_path = data_dir / "tridea.db"
        docs_path = data_dir / "generated"
        result = run_path_probe({
            "LOCALAPPDATA": str(local_app_data),
            "TRIDEA_DB_PATH": None,
            "DOCS_OUTPUT_DIR": None,
        })

        assert_cli_ok(result, contains=("__CLI_DONE__",), ctx="path-probe/default")
        lines = [l for l in result.stdout.strip().splitlines() if l != "__CLI_DONE__"]
        assert Path(lines[-2]) == db_path.resolve()
        assert Path(lines[-1]) == docs_path
        assert data_dir.is_dir()
        assert not db_path.exists()
        assert not docs_path.exists()


def test_windows_missing_local_app_data_falls_back_to_user_profile():
    with tempfile.TemporaryDirectory() as tmp:
        user_profile = Path(tmp) / "User Profile"
        data_dir = user_profile / "AppData" / "Local" / "Tridea"
        result = run_path_probe({
            "LOCALAPPDATA": None,
            "USERPROFILE": str(user_profile),
            "HOME": str(user_profile),
            "TRIDEA_DB_PATH": None,
            "DOCS_OUTPUT_DIR": None,
        })

        assert_cli_ok(result, contains=("__CLI_DONE__",), ctx="path-probe/localappdata")
        lines = [l for l in result.stdout.strip().splitlines() if l != "__CLI_DONE__"]
        assert Path(lines[-2]) == (data_dir / "tridea.db").resolve()
        assert Path(lines[-1]) == data_dir / "generated"
        assert data_dir.is_dir()
        assert not (data_dir / "tridea.db").exists()


def test_explicit_database_and_docs_overrides_win():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "Override Root"
        db_path = root / "custom" / "data.db"
        docs_path = root / "custom" / "specs"
        result = run_path_probe({
            "LOCALAPPDATA": str(root / "Local App Data"),
            "TRIDEA_DB_PATH": str(db_path),
            "DOCS_OUTPUT_DIR": str(docs_path),
        })

        assert_cli_ok(result, contains=("__CLI_DONE__",), ctx="path-probe/fallback")
        lines = [l for l in result.stdout.strip().splitlines() if l != "__CLI_DONE__"]
        assert Path(lines[-2]) == db_path.resolve()
        assert Path(lines[-1]) == docs_path
        assert db_path.parent.is_dir()
        assert not db_path.exists()
        assert not docs_path.exists()
