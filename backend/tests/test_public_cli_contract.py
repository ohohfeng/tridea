"""公开 CLI 资源与解释器契约；仅离线或合成入口，不启动服务。"""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

import app.cli as cli

BACKEND_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND_ROOT.parent


@pytest.fixture
def offline_cli(monkeypatch, tmp_path):
    for name in ('HOME', 'USERPROFILE', 'LOCALAPPDATA', 'APPDATA'):
        location = tmp_path / name.lower()
        location.mkdir()
        monkeypatch.setenv(name, str(location))
    monkeypatch.delenv('TRIDEA_TOKEN', raising=False)
    monkeypatch.setenv('TRIDEA_BASE_URL', 'http://tridea-offline.invalid')
    monkeypatch.setenv('NO_PROXY', 'localhost,127.0.0.1,::1,[::1]')
    monkeypatch.setenv('no_proxy', 'localhost,127.0.0.1,::1,[::1]')
    calls = []

    def no_request(request):
        calls.append(request)
        raise AssertionError('offline command attempted an HTTP request')

    def no_connect(*args, **kwargs):
        raise AssertionError('offline command attempted a socket connection')

    monkeypatch.setattr(socket.socket, 'connect', no_connect)
    return httpx.MockTransport(no_request), calls


def test_skill_exports_public_document_offline(offline_cli, capsys):
    transport, calls = offline_cli
    assert cli.main(['skill'], transport=transport) == 0
    expected = (REPO_ROOT / 'docs' / 'public' / 'cli.md').read_text(encoding='utf-8')
    captured = capsys.readouterr()
    assert captured.out == expected.rstrip('\n') + '\n'
    assert captured.err == ''
    assert calls == []


def test_help_identifies_public_offline_contract(offline_cli, capsys):
    transport, calls = offline_cli
    with pytest.raises(SystemExit) as exc:
        cli.main(['--help'], transport=transport)
    assert exc.value.code == 0
    output = capsys.readouterr().out
    assert 'docs/public/cli.md' in output
    assert 'offline' in output
    assert calls == []


@pytest.mark.parametrize('json_mode', [False, True])
def test_missing_public_contract_fails_without_fallback(offline_cli, monkeypatch, tmp_path, capsys, json_mode):
    transport, calls = offline_cli
    # 只改本测试模块的资源基址，不改任何候选文件；此目录没有契约文件。
    monkeypatch.setattr(cli, '__file__', str(tmp_path / 'backend' / 'app' / 'cli.py'))
    args = ['--json', 'skill'] if json_mode else ['skill']
    with pytest.raises(cli.CliError) as exc:
        cli.main(args, transport=transport)
    assert exc.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == ''
    if json_mode:
        payload = json.loads(captured.err)
        assert payload['ok'] is False
        assert payload['error']['exit_code'] == 2
        assert 'docs/public/cli.md' in payload['error']['message']
    else:
        assert 'docs/public/cli.md' in captured.err
    assert calls == []


def _shell_command(backend, shell):
    if shell == 'cmd':
        if os.name != 'nt':
            pytest.skip('Windows CMD entry requires Windows')
        return [str(backend / 'tridea.cmd')]
    if os.name == 'nt':
        bash = Path('C:/Program Files/Git/bin/bash.exe')
        if not bash.is_file():
            pytest.skip('Git Bash is unavailable')
        return [str(bash), str(backend / 'tridea')]
    sh = shutil.which('sh')
    if sh is None:
        pytest.skip('POSIX shell is unavailable')
    return [sh, str(backend / 'tridea')]


def _copy_interpreter(root, relative):
    executable = root / relative
    executable.parent.mkdir(parents=True)
    # Windows venv 的 redirector 只使用本轮解释器的 base，不读取用户配置。
    base = Path(getattr(sys, '_base_executable', sys.executable))
    source = Path(sys.executable) if os.name == 'nt' else base
    shutil.copy2(source, executable)
    (root / 'pyvenv.cfg').write_text(
        f'home = {base.parent}\ninclude-system-site-packages = false\n', encoding='utf-8')
    return executable


def _shell_layout(tmp_path):
    backend = tmp_path / 'repo with spaces' / 'backend'
    backend.mkdir(parents=True)
    for name in ('tridea', 'tridea.cmd'):
        shutil.copy2(BACKEND_ROOT / name, backend / name)
    (backend / 'tridea.py').write_text(
        'import json, os, sys\n'
        'print(json.dumps({"python": sys.executable, "cwd": os.getcwd(), "argv": sys.argv[1:]}))\n'
        'raise SystemExit(37)\n', encoding='utf-8')
    _copy_interpreter(backend / '.venv-p1', 'Scripts/python.exe')
    path_python = _copy_interpreter(tmp_path / 'path python', 'Scripts/python.exe' if os.name == 'nt' else 'bin/python')
    env = dict(os.environ)
    env.pop('PYTHONPATH', None)
    env['PATH'] = str(path_python.parent) + os.pathsep + env.get('PATH', '')
    env['PYTHONNOUSERSITE'] = '1'
    env['PYTHONDONTWRITEBYTECODE'] = '1'
    env['MSYS_NO_PATHCONV'] = '1'
    env['MSYS2_ARG_CONV_EXCL'] = '*'
    env['NO_PROXY'] = env['no_proxy'] = 'localhost,127.0.0.1,::1,[::1]'
    cwd = tmp_path / 'caller with spaces'
    cwd.mkdir()
    return backend, path_python, env, cwd


@pytest.mark.parametrize('shell,relative', [
    ('cmd', 'Scripts/python.exe'), ('cmd', None),
    ('sh', 'Scripts/python.exe'), ('sh', 'bin/python'), ('sh', None),
])
def test_shell_selects_public_venv_and_preserves_cwd_args_exit(tmp_path, shell, relative):
    backend, path_python, env, cwd = _shell_layout(tmp_path)
    command = _shell_command(backend, shell)
    chosen = _copy_interpreter(backend / '.venv', relative) if relative else path_python
    proc = subprocess.run(command + ['two words', '--sentinel=value'], cwd=cwd, env=env,
                          capture_output=True, text=True, timeout=30, check=False)
    assert proc.returncode == 37, (proc.stdout, proc.stderr)
    payload = json.loads(proc.stdout)
    assert Path(payload['python']).samefile(chosen), payload
    assert Path(payload['cwd']).samefile(cwd), payload
    assert payload['argv'] == ['two words', '--sentinel=value'], payload
    assert proc.stderr == ''


@pytest.mark.parametrize('shell', ['cmd', 'sh'])
def test_selected_interpreter_without_httpx_fails_loudly(tmp_path, shell):
    backend, _, env, cwd = _shell_layout(tmp_path)
    command = _shell_command(backend, shell)
    relative = 'Scripts/python.exe' if os.name == 'nt' else 'bin/python'
    _copy_interpreter(backend / '.venv', relative)
    shutil.copy2(BACKEND_ROOT / 'tridea.py', backend / 'tridea.py')
    (backend / 'app').mkdir()
    (backend / 'app' / '__init__.py').write_text('', encoding='utf-8')
    shutil.copy2(BACKEND_ROOT / 'app' / 'cli.py', backend / 'app' / 'cli.py')
    proc = subprocess.run(command + ['--help'], cwd=cwd, env=env,
                          capture_output=True, text=True, timeout=30, check=False)
    assert proc.returncode == 2, (proc.stdout, proc.stderr)
    assert proc.stdout == ''
    assert 'tridea CLI requires httpx: pip install httpx' in proc.stderr
    assert 'Traceback' not in proc.stderr


@pytest.mark.parametrize('shell', ['py', 'cmd', 'sh'])
def test_real_entries_export_skill_with_poisoned_env(offline_cli, tmp_path, shell):
    env = dict(os.environ)
    env.pop('PYTHONPATH', None)
    env['PATH'] = str(Path(sys.executable).parent) + os.pathsep + env.get('PATH', '')
    env['MSYS_NO_PATHCONV'] = '1'
    env['MSYS2_ARG_CONV_EXCL'] = '*'
    env['NO_PROXY'] = env['no_proxy'] = 'localhost,127.0.0.1,::1,[::1]'
    command = ([sys.executable, str(BACKEND_ROOT / 'tridea.py')] if shell == 'py'
               else _shell_command(BACKEND_ROOT, shell))
    cwd = tmp_path / 'offline caller with spaces'
    cwd.mkdir()
    proc = subprocess.run(command + ['skill'], cwd=cwd, env=env,
                          capture_output=True, text=True, encoding='utf-8', timeout=30, check=False)
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    expected = (REPO_ROOT / 'docs' / 'public' / 'cli.md').read_text(encoding='utf-8')
    assert proc.stdout == expected.rstrip('\n') + '\n'
    assert proc.stderr == ''


def test_json_pagination_uses_configured_url_and_token(offline_cli, monkeypatch, capsys):
    monkeypatch.setenv('TRIDEA_BASE_URL', 'http://preview.invalid/')
    monkeypatch.setenv('TRIDEA_TOKEN', 'synthetic-cli-contract-token')
    seen = []
    payload = {'items': [], 'total': 3}

    def respond(request):
        seen.append(request)
        assert request.method == 'GET'
        assert str(request.url) == 'http://preview.invalid/api/tasks?page=2&size=1'
        assert request.headers['X-Tridea-Token'] == 'synthetic-cli-contract-token'
        return httpx.Response(200, json=payload)

    assert cli.main(['--json', 'task', 'ls', '--page', '2', '--size', '1'],
                    transport=httpx.MockTransport(respond)) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out) == payload
    assert captured.err == ''
    assert len(seen) == 1


@pytest.mark.parametrize('status,code', [(401, 3), (409, 4), (422, 2), (503, 1)])
def test_json_http_errors_preserve_documented_exit_codes(offline_cli, capsys, status, code):
    def respond(request):
        assert request.url.path == '/api/agent/policy'
        return httpx.Response(status, json={'detail': 'synthetic failure'})

    with pytest.raises(cli.CliError) as exc:
        cli.main(['--json', 'policy'], transport=httpx.MockTransport(respond))
    assert exc.value.code == code
    captured = capsys.readouterr()
    assert captured.out == ''
    payload = json.loads(captured.err)
    assert payload['ok'] is False
    assert payload['error']['exit_code'] == code


def test_ci_prepares_same_checkout_before_pytest_and_isolates_runtime():
    workflow = (REPO_ROOT / '.github' / 'workflows' / 'ci.yml').read_text(encoding='utf-8')
    application = workflow.split('  application:\n', 1)[1]
    assert '    needs: publication\n' in application
    operations = ['npm ci --no-audit --no-fund', 'npm run typecheck', 'npm run build', 'python -m pytest']
    positions = [application.index(operation) for operation in operations]
    assert positions == sorted(positions), 'frontend preparation must precede pytest in the same application job'
    assert application.count('actions/checkout@') == 1
    runtime = application.split('      - name: Backend tests in an isolated runtime\n', 1)[1]
    assert '        shell: pwsh\n' in runtime
    assert "[guid]::NewGuid().ToString('N')" in runtime
    assert 'New-Item -ItemType Directory -Path $root' in runtime
    assert "--basetemp (Join-Path $root 'pytest')" in runtime
    required = {'TEMP', 'TMP', 'TMPDIR', 'HOME', 'USERPROFILE', 'LOCALAPPDATA', 'APPDATA',
                'TRIDEA_DB_PATH', 'TRIDEA_REQ_STORE_DIR', 'DOCS_OUTPUT_DIR', 'TRIDEA_ISSUE_INDEX',
                'TRIDEA_ISSUE_INDEX_MD', 'TRIDEA_ISSUE_INDEX_LOG', 'TRIDEA_SCAN_ROOT',
                'TRIDEA_FILE_SCAN_BASE', 'TRIDEA_ARCHIVE_ROOT', 'TRIDEA_PENDING_DELETE_DIR',
                'TRIDEA_STAGING_TEST_ROOT'}
    assignments = {line.strip().split(' = ', 1)[0] for line in runtime.splitlines() if ' = ' in line}
    assert required <= assignments
    assert "Remove-Item ('Env:' + $item.Name)" in runtime
    for name in ('TRIDEA_BACKGROUND_TASKS', 'TRIDEA_FILE_EXECUTOR', 'TRIDEA_ISSUE_INDEX_REFRESH', 'TRIDEA_REQ_DERIVATION_SYNC'):
        assert f"{name} = '0'" in runtime


def test_readme_keeps_development_and_demo_disclaimer():
    readme = (REPO_ROOT / 'README.md').read_text(encoding='utf-8')
    assert '开发状态与演示免责声明' in readme
    assert 'Tridea 仍在开发中，功能尚未完善，正在持续优化。' in readme
    assert '请仅在隔离环境中使用合成数据评估，不要用于生产或关键业务。' in readme
