"""Public release defaults and mount mapping regression checks."""
import os
from pathlib import Path
import subprocess
import sys

BACKEND=Path(__file__).resolve().parents[1]


def run(code, tmp_path, extra=None):
    env=dict(os.environ)
    for key in ("TRIDEA_HOST_PREFIX","TRIDEA_HOST_ROOT","TRIDEA_REQ_STORE_DIR","TRIDEA_REQ_DERIVATION_SYNC","TRIDEA_FILE_EXECUTOR","TRIDEA_BACKGROUND_TASKS","TRIDEA_SCAN_ROOT","TRIDEA_ARCHIVE_ROOT","TRIDEA_PENDING_DELETE_DIR"):
        env.pop(key,None)
    env.update({"LOCALAPPDATA":str(tmp_path/"local"),"HOME":str(tmp_path/"home"),"TRIDEA_DB_PATH":str(tmp_path/"test.db"),"PYTHONDONTWRITEBYTECODE":"1"})
    env.update(extra or {})
    result=subprocess.run([sys.executable,"-B","-c",code],cwd=BACKEND,env=env,capture_output=True,text=True)
    assert result.returncode==0,result.stdout+result.stderr


def test_new_clone_defaults_do_not_read_external_store_or_execute_files(tmp_path):
    run('''from app.config import default_data_dir, settings, to_host_path
from app.services import req_derivation, file_executor, file_dispose, file_scan
from app.api import files
assert req_derivation.STORE_DIR == default_data_dir() / "derived"
assert req_derivation._req_derivation_sync_enabled() is False
assert file_executor.EXECUTOR_ENABLED is False
assert file_executor._DEFAULT_PENDING_DELETE_DIR == str(default_data_dir() / "pending-delete")
assert file_dispose.ARCHIVE_ROOT == str(default_data_dir() / "archive")
assert file_scan.DEFAULT_ROOT == files.DEFAULT_ROOT == str(default_data_dir() / "inbox")
assert settings.HOST_ROOT == settings.HOST_PREFIX == ""
assert to_host_path("X:/Workspace/project") == "X:/Workspace/project"
''',tmp_path)


def test_mapping_requires_explicit_root_and_preserves_windows_path_semantics(tmp_path):
    run(r'''from app.config import to_host_path
assert to_host_path("X:/Workspace/project/file.txt") == "/workspace/project/file.txt"
assert to_host_path(r"X:\Workspace\project\file.txt") == r"/workspace\project\file.txt"
assert to_host_path("X:/Workspace-other/file.txt") == "X:/Workspace-other/file.txt"
assert to_host_path(r"\\fileserver.example.test\share\file.txt") == r"\\fileserver.example.test\share\file.txt"
''',tmp_path,{"TRIDEA_HOST_ROOT":"X:/Workspace","TRIDEA_HOST_PREFIX":"/workspace"})


def test_sync_and_executor_enable_only_by_explicit_opt_in(tmp_path):
    run('''from app.services import req_derivation, file_executor
assert req_derivation._req_derivation_sync_enabled() is True
assert file_executor.EXECUTOR_ENABLED is True
''',tmp_path,{"TRIDEA_REQ_DERIVATION_SYNC":"1","TRIDEA_FILE_EXECUTOR":"1"})
