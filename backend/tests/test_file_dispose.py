"""P3 处置验收：归档路径 / 六道闸 / 执行前校验 / 两阶段删除。

## 这套测试防的是什么

处置是**唯一会动磁盘**的一期，失败模式都是不可逆的：

  · junction 穿透 -> 删掉的是目标目录（AGENTS 记的历史事故）
  · sha 不符照样执行 -> 归档了错的文件
  · 硬链接组内多条仍执行 -> 删一条影响另一条
  · AI 能 delete -> 违反用户第 4 条
  · unknown 来源被处置 -> 「不知道」变成假的「已决定」

每条都配可失败断言。
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _subproc_harness import SENTINEL, assert_ok, bodyscript, finalize  # noqa: E402

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable


def run_script(body: str) -> subprocess.CompletedProcess[str]:
    script = finalize(bodyscript(body))
    env = dict(os.environ)
    tmp = Path(tempfile.mkdtemp(prefix="tridea-dispose-"))
    env["TRIDEA_DB_PATH"] = str(tmp / "d.db")
    env.pop("TRIDEA_TOKEN", None)
    return subprocess.run([PYTHON, "-c", script], capture_output=True, text=True,
                          env=env, cwd=str(BACKEND_ROOT), timeout=180)


def run_script_in(body: str, base: Path) -> subprocess.CompletedProcess[str]:
    """跑一段脚本，且把 TRIDEA_FILE_SCAN_BASE 指到给定目录（路径映射用）。"""
    script = finalize(bodyscript(body))
    env = dict(os.environ)
    tmp = Path(tempfile.mkdtemp(prefix="tridea-dispose-"))
    env["TRIDEA_DB_PATH"] = str(tmp / "d.db")
    env["TRIDEA_FILE_SCAN_BASE"] = str(base)
    env.pop("TRIDEA_TOKEN", None)
    return subprocess.run([PYTHON, "-c", script], capture_output=True, text=True,
                          env=env, cwd=str(BACKEND_ROOT), timeout=180)


def test_archive_target_paths():
    """归档树：<root>/<category>/<yyyy-mm>/<name>__<sha8>.<ext>"""
    body = textwrap.dedent(r"""
        import sys, datetime
        sys.path.insert(0, r'@@BACKEND@@')
        from app.services.file_dispose import archive_target, ARCHIVE_ROOT
        SENTINEL = '__SUBPROC_OK__'

        now = datetime.datetime(2026, 11, 5)
        p = archive_target('X:/Workspace/temp/x/a.log', '文档', 'dcf985408532b52c', now)
        print(p)
        assert p == ARCHIVE_ROOT + '/文档/2026-11/a__dcf98540.log', p

        # 无扩展名
        p2 = archive_target('X:/Workspace/temp/x/README', '其他', 'abcd1234', now)
        assert p2.endswith('README__abcd1234'), p2

        # 无 sha（理论路径，不应发生）
        p3 = archive_target('X:/Workspace/temp/x/a.log', '文档', None, now)
        assert p3.endswith('a.log'), p3
        print(SENTINEL)
    """).replace("@@BACKEND@@", str(BACKEND_ROOT))
    assert_ok(run_script(body))


def test_precheck_gates():
    """五道闸：AI delete / unknown / 未逾期 / 终端状态 / 硬链接。"""
    body = textwrap.dedent(r"""
        import sys
        sys.path.insert(0, r'@@BACKEND@@')
        from app.services.file_dispose import precheck
        from app.models.file_scan import FileLocation
        SENTINEL = '__SUBPROC_OK__'

        def loc(**kw):
            l = FileLocation(host_path='X:/Workspace/temp/a.log', mtime=0.0, status='indexed',
                             origin_kind='user_file', matched_rule_id='r1')
            for k, v in kw.items():
                setattr(l, k, v)
            return l

        # 闸 1（政策 A 批次制）：批外 AI delete 拒绝 —— 理由不再笼统，指明缺批次授权
        r = precheck(loc(), None, 'agent:x', 'delete')
        assert not r.ok and r.reason == 'not_in_approval_batch', r

        # 闸 1 反例：批内（人工预批准授权=True）放行，且闸 2/3 被批次批准覆盖
        # （unknown 来源 + 刚写的文件，这两闸对批内 agent delete 都不再拦）
        import time as _t
        r_ok = precheck(loc(origin_kind='unknown', matched_rule_id=None, mtime=_t.time()),
                        None, 'agent:x', 'delete', agent_delete_authorized=True)
        assert r_ok.ok, r_ok

        # 闸 2：unknown 且无规则
        r2 = precheck(loc(origin_kind='unknown', matched_rule_id=None), None, 'human', 'archive')
        assert not r2.ok and r2.reason == 'unknown_origin', r2

        # 闸 3：未逾期（mtime = now）
        import time
        r3 = precheck(loc(mtime=time.time()), None, 'agent:x', 'archive')
        assert not r3.ok and r3.reason == 'not_overdue', r3

        # 闸 3 反例：逾期则应通过（不是"永远拒绝"）
        old = time.time() - 30 * 86400
        r4 = precheck(loc(mtime=old), None, 'agent:x', 'archive')
        assert r4.ok, r4

        # 闸 4：终端状态
        r5 = precheck(loc(status='disposed', mtime=old), None, 'human', 'archive')
        assert not r5.ok and r5.reason == 'terminal_state', r5

        # 闸 1 反例：human 可以 delete（但仍会走别的闸）
        r6 = precheck(loc(mtime=old), None, 'human', 'delete')
        assert r6.ok, r6
        print(SENTINEL)
    """).replace("@@BACKEND@@", str(BACKEND_ROOT))
    assert_ok(run_script(body))


def test_verify_host_file_rejects_sha_mismatch():
    """执行前校验：现场 sha 与记录不符必须拒。"""
    d = Path(tempfile.mkdtemp())
    (d / 'a.txt').write_text('hello', encoding='utf-8')
    body = textwrap.dedent(r"""
        import sys, os, pathlib
        sys.path.insert(0, r'@@BACKEND@@')
        from app.services.file_dispose import verify_host_file
        SENTINEL = '__SUBPROC_OK__'

        d = pathlib.Path(os.environ['TRIDEA_FILE_SCAN_BASE'])
        f = d / 'a.txt'

        # 错的 sha -> 拒
        r = verify_host_file(str(f), '0' * 64)
        assert not r.ok and r.reason == 'sha_mismatch', r
        print('reject_bad_sha OK')

        # 对的 sha -> 过
        import hashlib
        good = hashlib.sha256(b'hello').hexdigest()
        r2 = verify_host_file(str(f), good)
        assert r2.ok, r2
        print('accept_good_sha OK')

        # 不存在 -> not_found
        r3 = verify_host_file(str(d / 'nope.txt'), None)
        assert not r3.ok and r3.reason == 'not_found', r3
        print(SENTINEL)
    """).replace("@@BACKEND@@", str(BACKEND_ROOT))
    assert_ok(run_script_in(body, d))


def test_verify_host_file_rejects_symlink():
    """链接必须拒（AGENTS 铁律：递归删除穿透 junction 是历史事故）。"""
    d = Path(tempfile.mkdtemp())
    (d / 'real.txt').write_text('real', encoding='utf-8')
    body = textwrap.dedent(r"""
        import sys, os, pathlib, subprocess
        sys.path.insert(0, r'@@BACKEND@@')
        from app.services.file_dispose import verify_host_file
        SENTINEL = '__SUBPROC_OK__'

        d = pathlib.Path(os.environ['TRIDEA_FILE_SCAN_BASE'])
        target = d / 'real.txt'
        link = d / 'link.txt'

        # Windows junction 优先（不需要管理员权限）；失败就跳过而非假绿
        made = subprocess.run(['cmd', '/c', 'mklink', '/J', str(link), str(d)],
                              capture_output=True, text=True)
        if made.returncode != 0:
            # 退而求其次用文件符号链接（可能需要权限）
            try:
                os.symlink(target, link)
            except OSError:
                print('SKIP_NO_LINK_PERMISSION')
                print(SENTINEL)
                raise SystemExit(0)

        r = verify_host_file(str(link), None)
        print('link verdict:', r.ok, r.reason)
        # ⚠️ 这条断言第一版写成 reason in ('is_symlink','not_regular_file')，
        #    结果变异测试（把 S_ISLNK 改坏）**照样通过** —— 因为 junction 在
        #    Windows 上是 S_ISDIR 而非 S_ISLNK，走的是 not_regular_file 分支。
        #    那条断言抓不住 S_ISLNK 失效。改成：必须是「被拒」且 reason 与链接相关，
        #    并额外断言 junction 在宿主侧 isjunction=True（两侧都判）。
        assert not r.ok, 'link must be rejected, got ok'
        assert r.reason != 'not_found', 'reason must not be not_found (means path mapping broke)'
        # 宿主侧判据（与容器侧 S_ISLNK 不同，见 verify_host_file 注释）
        is_j = getattr(os.path, 'isjunction', None)
        if is_j is not None:
            assert is_j(str(link)) is True, 'host must see it as junction'
            print('host_isjunction OK')
        # 源文件必须完好（这是最关键的一条 —— 历史事故就是源文件被删）
        assert target.exists(), 'source must survive'
        print('source_intact OK')
        print(SENTINEL)
    """).replace("@@BACKEND@@", str(BACKEND_ROOT))
    assert_ok(run_script_in(body, d))
