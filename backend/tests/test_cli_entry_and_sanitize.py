"""CLI 入口补强（P0-A sanitize / P0-B 任意 cwd 入口 / P1 task stats）。

## 本文件要防的东⻄（都不是假想，是开发中真踩到的）

1. **「含 ':' 就交给 URLPattern」是错的简版判据**（第一版就这么写，实测翻车）：
   它把合法的 `::1`（纯 IPv6 回环，httpx 走 `is_ipv6_hostname` 分支，处理得好好的）
   一起滤掉了 —— 连同它的 `[::1]` 邻居一起消失 ⇒ **静默收窄一台正常机器的回环豁免面**。
   合法项被误伤比不修更坏：调用方看不出少了什么。
   ⇒ 守门用例：`test_legal_items_survive`（逐项参数化）+ `test_mixed_list_drops_only_the_broken_one`。

2. **`URLPattern` 带 lru_cache，同进程里连探两个坏项会互相污染**：
   实测探完 `[::1]` 之后紧跟探 `192.0.2.0/8` 会被误判成「崩」，顺序反过来又会被误判成「好」。
   ⇒ 漂移用例**每项单开一个进程**（`test_verdict_matches_httpx_ground_truth`）。

3. **回滚本身也会失败**：第一版的回滚循环对「写入路径每次都炸」的注入是无效的 ——
   它自己也会炸，结果是 env 里 `[::1]` **已被滤掉**而报告写着 `changed=False / error=None`
   ⇒ 静默半改。⇒ 边界改成「**改不了就绝不声称没改**」，
   用例 `test_write_failure_never_claims_a_clean_env` 钉这条。

4. **负向对照必须真的会红**：`test_negative_control_without_sanitize_httpx_explodes`
   在同一个毒化环境里**不调** sanitize，断言 httpx 果然崩 —— 它证明的是「santize 是承重的」，
   而不是「环境恰好干净」。httpx 哪天自己变宽容，这条会红，那正是我们想知道的。

## 隔离

本文件**不碰 127.0.0.1:8010**：端到端用例起一台 uvicorn 子进程 + 临时库（`TRIDEA_DB_PATH`），
CLI 子进程用 `TRIDEA_BASE_URL` 指过去。纯计算用例连服务器都不需要。
"""
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT))

import app.cli as cli  # noqa: E402  （同进程：只做纯计算/环境用例，不启 app）
import app.no_proxy_guard as guard  # noqa: E402  （实现的真身；cli 只是转出）
from app.cli import (  # noqa: E402
    _fault_probe,
    _no_proxy_dropped,
    sanitize_no_proxy_env,
)

# 卡 R-20260929：sanitize 的实现自 cli.py 抽到了 app/no_proxy_guard.py（cli 转出同名符号，
# 保持既有调用方不变）。**注入点必须打在真身所在模块**：monkeypatch `cli._pattern_ok`
# 只会替换 cli 命名空间里的那个引用，而 sanitize 内部调的是 guard 模块里的名字 ⇒
# 注入静默失效、用例变成空转。实测就是这么红了一次（AttributeError 暴露）；
# 所以下面统一 patch `guard.*`，并在断言里确认注入真的生效。

# 子进程使用运行本套测试的解释器；公开入口的 .venv/PATH 选择另由合成布局覆盖。
PYTHON = sys.executable

#: DSH 工具子进程实测的那个值 —— 本卡修的就是它（机器级 env 是对的，污染只发生在子进程里）。
POISONED = 'localhost,127.0.0.1,::1,[::1]'

#: httpx 0.28.1 判据的真值表（每项一个独立子进程实测，见 _fault_probe 的注释）。
#: 左边是项，右边是 httpx 的真实行为：'ok' = 能吃下，'crash' = 构造客户端就炸。
ITEM_TRUTH = [
    ('localhost', 'ok'),
    ('127.0.0.1', 'ok'),
    ('192.0.2.0/8', 'ok'),
    ('::1', 'ok'),            # <- 合法 IPv6，绝不许被误伤
    ('[::1]', 'crash'),       # <- 本卡的元凶
    ('*.example.com', 'ok'),
    ('*', 'ok'),
    ('foo.example.com', 'ok'),
    ('myhost:8080', 'ok'),
    ('foo:bad', 'crash'),
    ('http://ok:1', 'ok'),
    ('http://bad:x', 'crash'),
    ('2001:db8::/32', 'crash'),
]

LEGAL_ITEMS = [item for item, truth in ITEM_TRUTH if truth == 'ok']


@pytest.fixture
def clean_env(monkeypatch):
    """把两个 no_proxy 变量从本进程摘掉，用例自己决定放什么（不留脏值给邻居）。"""
    for name in ('no_proxy', 'NO_PROXY'):
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def _set_env(monkeypatch, value: str, names=('no_proxy', 'NO_PROXY')):
    for name in names:
        monkeypatch.setenv(name, value)


# ── P0-A ① 毒化环境被过滤掉，且 httpx 真的能建起来 ─────────────────────────────
def test_poisoned_env_is_filtered_and_httpx_client_builds(clean_env):
    """核心验收：`[::1]` 被滤掉 ⇒ httpx 构造客户端不再崩。

    断言落在**构造成功**这一点上（崩点在 Client.__init__，不需要任何 I/O）。
    """
    _set_env(clean_env, POISONED)
    report = sanitize_no_proxy_env()

    assert report['changed'] is True, report
    assert report['error'] is None, report
    # 两个名字都读一遍（Windows 上是同一个槽，POSIX 上是两个真变量；两种都得对）
    for name in ('no_proxy', 'NO_PROXY'):
        assert os.environ[name] == 'localhost,127.0.0.1,::1', (name, os.environ[name])
    assert list(report['variables'].values())[0]['dropped'] == ['[::1]'], report
    # 合法项一个不少（含 ::1：它会留在这里，不是被顺手删掉）
    assert '::1' in os.environ['no_proxy'].split(',')
    # 真正的验收：不崩
    client = httpx.Client(base_url='http://127.0.0.1:1', timeout=0.01)
    client.close()


# ── P0-A ② 负向对照：不调 sanitize 就得崩（证明上面那条不是空转）───────────────
def test_negative_control_without_sanitize_httpx_explodes(clean_env):
    """把 sanitize 关掉（本用例**不调用**它）⇒ 同一个毒化环境里 httpx 必须炸。

    这条是 P0-A 的承重证明：如果哪天 httpx 自己变宽容、这条红了，
    那说明「CLI 自带 sanitize」已不再必要 —— 那是要人去看的信息，不是要改绿的噪音。
    """
    _set_env(clean_env, POISONED)
    with pytest.raises(httpx.InvalidURL) as exc:
        httpx.Client(base_url='http://127.0.0.1:1', timeout=0.01)
    assert "':1]'" in str(exc.value), exc.value


# ── P0-A ③ 合法项一个都不许被误伤 ────────────────────────────────────────────
@pytest.mark.parametrize('item', LEGAL_ITEMS)
def test_legal_items_survive(clean_env, item):
    """逐项：把 env 设成只含这一个合法项 ⇒ 必须原样保留、且报告 changed=False。"""
    _set_env(clean_env, item)
    report = sanitize_no_proxy_env()
    assert report['changed'] is False, (item, report)
    assert report['variables'] == {}, (item, report)
    for name in ('no_proxy', 'NO_PROXY'):
        assert os.environ[name] == item, (item, name, os.environ[name])


def test_mixed_list_drops_only_the_broken_one(clean_env):
    """混合列表：只丢 `[::1]`，其余逐字保持、顺序不变。"""
    mixed = 'localhost,127.0.0.1,192.0.2.0/8,::1,*.internal.example,foo.example.com,[::1],myhost:8080'
    _set_env(clean_env, mixed)
    report = sanitize_no_proxy_env()
    expected = mixed.replace(',[::1]', '')
    assert os.environ['no_proxy'] == expected, os.environ['no_proxy']
    assert os.environ['NO_PROXY'] == expected, os.environ['NO_PROXY']
    (entry,) = report['variables'].values()          # Windows 上就一条（两个名字同一槽）
    assert entry == {'before': 8, 'after': 7, 'dropped': ['[::1]']}, report


def test_machine_level_value_is_touched_by_nothing(clean_env):
    """机器级那一份（`localhost,127.0.0.1`，HKCU\\Environment 的正确值）必须逐字不动。"""
    _set_env(clean_env, 'localhost,127.0.0.1')
    report = sanitize_no_proxy_env()
    assert report == {'changed': False, 'variables': {}, 'error': None}, report
    assert os.environ['NO_PROXY'] == 'localhost,127.0.0.1'


def test_star_short_circuits_exactly_like_httpx(clean_env):
    """`*` 之后 httpx 立刻 return {}（不再消费后面的项）⇒ 后面的坏项也不该被动。

    误滤这里的 `x:bad` 看起来无害，但那等于 CLI 在描述一个**httpx 不会走**的路径，
    属于第二份真相源。
    """
    _set_env(clean_env, 'localhost,*,x:bad,[::1]')
    report = sanitize_no_proxy_env()
    assert report['changed'] is False, report
    assert os.environ['no_proxy'] == 'localhost,*,x:bad,[::1]'


# ── P0-A ④ 出错时不许改 env；改不了也不许声称没改 ──────────────────────────────
def test_error_path_leaves_env_byte_identical(clean_env, monkeypatch):
    """探测阶段抛异常 ⇒ 原样放行：env 逐字不变、error 带异常类型。"""
    value = 'localhost,[::1]'
    _set_env(clean_env, value)
    before = {n: os.environ[n] for n in ('no_proxy', 'NO_PROXY')}

    real = guard._pattern_ok
    calls = {'n': 0}

    def boom(pattern):
        calls['n'] += 1
        if calls['n'] == 1:
            return real(pattern)      # 让第一个变量先被算出来
        raise RuntimeError('injected failure')

    monkeypatch.setattr(guard, '_pattern_ok', boom)
    report = sanitize_no_proxy_env()

    after = {n: os.environ[n] for n in ('no_proxy', 'NO_PROXY')}
    assert calls['n'] >= 2, calls          # 断言注入真的生效（否则本用例是空转）
    assert after == before, (before, after)
    assert report['changed'] is False
    assert 'RuntimeError: injected failure' == report['error'], report


def test_write_failure_never_claims_a_clean_env(clean_env, monkeypatch):
    """写入阶段炸掉时的**诚实边界**：要么 env 原样，要么 error 里写明回滚失败。

    ⚠️ 这条**不是**「保证一定不改」—— 写坏掉的进程里做不到那个保证。
    它保证的是「**绝不谎报**」：改了而报告说没改，是最坏的一种静默。
    """
    # ⚠️ 用「两个真变量」的替身来测，而不是本机真实的 os.environ：
    # Windows 上 `no_proxy` 与 `NO_PROXY` 是**同一个槽**（归一为一个键），
    # ⇒ 落笔只有一次写入，**回滚分支在本机永远走不到** ⇒ 拿真 environ 测这一条只会空转。
    # 替身模拟 POSIX 的两个独立变量，才能把「写到第二个才炸」这条路径真正走一遍。
    class TwoVarEnv(dict):
        """POSIX 式替身：no_proxy / NO_PROXY 是两个互不相干的键。"""

        def __init__(self, *, fail_writes_after=None, fail_restore=False):
            super().__init__({'no_proxy': 'localhost,[::1]', 'NO_PROXY': 'localhost,[::1]'})
            self.writes = []
            self._fail_after = fail_writes_after
            self._fail_restore = fail_restore

        def __setitem__(self, key, value):
            self.writes.append((key, value))
            # 第 1 次写 = 正常落笔的 no_proxy；第 2 次写 = 落笔 NO_PROXY（注入点）；
            # 第 3 次起 = 回滚写入（同样注入失败）
            if self._fail_after is not None and len(self.writes) > self._fail_after:
                raise OSError('injected write failure')
            if self._fail_restore and len(self.writes) >= 3:
                raise OSError('injected rollback failure')
            super().__setitem__(key, value)

    # 情形 A：写入阶段就炸 ⇒ 回滚也不可用 ⇒ 不变量被迫失守 ⇒ 必须**明说**
    fake = TwoVarEnv(fail_writes_after=1)  # noqa: F841 - 断言直接读它的写日志/终态
    monkeypatch.setattr(guard.os, 'environ', fake)
    try:
        report = sanitize_no_proxy_env()
    finally:
        monkeypatch.setattr(guard.os, 'environ', os.environ)

    assert len(fake.writes) >= 3, fake.writes        # 注入真的生效（否则本用例空转）
    assert report['changed'] is False, report
    assert report['error'], report
    assert 'rollback_failed' in report['error'], report
    assert report['variables'] == {}, report
    # 且**确实**有一个变量没恢复回去（诚实报告的前提是事实如此）
    assert fake['NO_PROXY'] == 'localhost', fake

    # 情形 B：回滚**成功** ⇒ error 里不该出现 rollback_failed（不许无中生有）
    class RestoreSucceeds(dict):
        def __init__(self):
            super().__init__({'no_proxy': 'localhost,[::1]', 'NO_PROXY': 'localhost,[::1]'})
            self.writes = []

        def __setitem__(self, key, value):
            self.writes.append((key, value))
            if len(self.writes) == 2:      # 只有"落笔第二个"这一次失败
                raise OSError('injected write failure')
            super().__setitem__(key, value)

    fake2 = RestoreSucceeds()
    monkeypatch.setattr(guard.os, 'environ', fake2)
    try:
        report2 = sanitize_no_proxy_env()
    finally:
        monkeypatch.setattr(guard.os, 'environ', os.environ)

    assert len(fake2.writes) >= 3, fake2.writes      # 落笔 + 回滚都发生过
    assert report2['changed'] is False, report2
    assert 'rollback_failed' not in (report2['error'] or ''), report2
    assert fake2['no_proxy'] == 'localhost,[::1]', fake2   # 逐字回滚
    assert fake2['NO_PROXY'] == 'localhost,[::1]', fake2


# ── P0-A ⑤ 不打印、不新增变量、报告不虚报份数、幂等 ─────────────────────────
def test_silent_and_creates_no_new_variables(clean_env, capsys):
    """sanitize **零输出**，且只原地改写、不新增/不删除变量。"""
    _set_env(clean_env, POISONED)
    keys_before = sorted(k for k in os.environ if k.lower() == 'no_proxy')
    assert keys_before, '用例自身要把变量设进去'

    report = sanitize_no_proxy_env()
    captured = capsys.readouterr()
    keys_after = sorted(k for k in os.environ if k.lower() == 'no_proxy')

    assert captured.out == '' and captured.err == '', (captured.out, captured.err)
    assert keys_after == keys_before, (keys_before, keys_after)
    # 被滤掉的原值只活在返回值里，不许出现在任何输出流
    assert '[::1]' not in captured.out and '[::1]' not in captured.err
    # 报告按**实际被改写的名字**记账，不按「我打算改几个」记账：
    # Windows 上 os.environ 的键大小写不敏感（no_proxy 与 NO_PROXY 是同一个变量），
    # POSIX 上它们是两个真变量。两种情况都断言「报告里的条目数 == 真实变量个数」。
    assert len(report['variables']) == len(keys_before), (report, keys_before)
    assert sum(v['dropped'].count('[::1]') for v in report['variables'].values()) >= 1
    for name, detail in report['variables'].items():
        assert name in os.environ, (name, report)
        assert '[::1]' not in os.environ[name]
        assert detail['dropped'] == ['[::1]'], detail


def test_sanitize_is_idempotent(clean_env):
    """第二次调用：无话可说（changed=False、env 不变）—— 否则就是每次调用都扰动环境。"""
    _set_env(clean_env, POISONED)
    first = sanitize_no_proxy_env()
    snapshot = os.environ['no_proxy']
    second = sanitize_no_proxy_env()
    assert first['changed'] is True
    assert second == {'changed': False, 'variables': {}, 'error': None}, second
    assert os.environ['no_proxy'] == snapshot


# ── P0-A ⑥ 漂移守门：我们的判据 vs httpx 的真值 ──────────────────────────────
@pytest.mark.parametrize('item,truth', ITEM_TRUTH)
def test_verdict_matches_httpx_ground_truth(item, truth):
    """逐项比对 `_no_proxy_dropped` 的判定与 httpx 的**真实行为**。

    真值由 `_fault_probe()` 现测（它直接调 httpx 的 `get_environment_proxies` +
    `URLPattern`），所以 httpx 升级后把某个形态挪出/搬进 else 分支时，这里会红 ——
    红在「我们想错了」，而不是让 CLI 悄悄滤错。

    ⚠️ **每项单开一个进程**：`URLPattern` 的 lru_cache 会让同进程的连续探测互相污染
    （实测：探完 `[::1]` 再探 `192.0.2.0/8` 会被误判成「崩」）。
    """
    probe_script = (
        'import json,sys;sys.path.insert(0, r' + repr(str(BACKEND_ROOT)) + ');'
        'from app.cli import _fault_probe;print(json.dumps(_fault_probe()))'
    )
    proc = subprocess.run([PYTHON, '-c', probe_script, item], cwd=str(BACKEND_ROOT),
                          capture_output=True, text=True, check=False)
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    measured = json.loads(proc.stdout.strip().splitlines()[-1])
    assert measured['item'] == item, measured
    ours = 'crash' if _no_proxy_dropped([item]) else 'ok'
    assert ours == measured['httpx'], (
        f'我们的判据与 httpx {httpx.__version__} 的真实行为不一致：item={item!r} '
        f'ours={ours} httpx={measured["httpx"]} detail={measured["detail"]!r}'
    )
    assert ours == truth, (item, ours, truth, measured)   # 顺带钉住写死的表本身


# ── P0-B 入口：任意 cwd ─────────────────────────────────────────────────────
def _run(cmd, cwd, env=None, timeout=90):
    return subprocess.run(cmd, cwd=str(cwd), env=env, capture_output=True, text=True,
                          timeout=timeout, check=False)


def test_launcher_runs_from_any_cwd_even_without_export(clean_env, tmp_path):
    """P0-B 验收：**任意 cwd** + **毒化 no_proxy** + **不做任何 export** ⇒ 仍然跑得起来。

    三件事必须同时成立，缺一条这条用例就失去意义：
      · cwd 不是 backend（修前必 `ModuleNotFoundError: No module named 'app'`）；
      · env 里 no_proxy 是 DSH 子进程那个毒值；
      · 不设 PYTHONPATH（否则测的是环境不是入口）。
    """
    env = {k: v for k, v in os.environ.items()
           if k.upper() not in ('PYTHONPATH', 'NO_PROXY', 'TRIDEA_BASE_URL')}
    env['no_proxy'] = POISONED
    env['NO_PROXY'] = POISONED
    env.pop('TRIDEA_TOKEN', None)

    proc = _run([PYTHON, str(BACKEND_ROOT / 'tridea.py'), '--help'], tmp_path, env)
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    assert 'usage: tridea' in proc.stdout, proc.stdout
    assert 'No module named' not in proc.stderr, proc.stderr


def test_negative_control_plain_m_module_fails_from_that_cwd(clean_env, tmp_path):
    """负向对照：**不用**入口、照修前的写法 `python -m app.cli` 从同一 cwd 跑 ⇒ 必须失败。

    这条证明入口是承重的（把人从「只能在 backend 下跑」救出来的是它，不是别的）。
    """
    env = {k: v for k, v in os.environ.items()
           if k.upper() not in ('PYTHONPATH', 'TRIDEA_BASE_URL')}
    env.pop('TRIDEA_TOKEN', None)
    proc = _run([PYTHON, '-m', 'app.cli', '--help'], tmp_path, env)
    assert proc.returncode != 0, proc.stdout
    assert "No module named 'app'" in proc.stderr, proc.stderr


def test_tridea_cmd_and_sh_shells_agree_with_the_py_entry(clean_env, tmp_path):
    """两个壳（Windows 的 `.cmd`、POSIX 的 `tridea`）与 `tridea.py` 输出**逐字相同**。

    为什么不是各测一遍完事：两个壳最容易漂移的正是「解释器怎么选 / 参数怎么透传」，
    逐字比对才能抓住「某个壳少透传了一层」。
    """
    env = {k: v for k, v in os.environ.items() if k.upper() != 'PYTHONPATH'}
    env.pop('TRIDEA_TOKEN', None)
    # 无仓内 .venv 时，PATH 回退也须使用本套测试已经安装依赖的解释器。
    env['PATH'] = str(Path(PYTHON).parent) + os.pathsep + env.get('PATH', '')
    base = _run([PYTHON, str(BACKEND_ROOT / 'tridea.py'), '--help'], tmp_path, env)
    assert base.returncode == 0, (base.stdout, base.stderr)

    shells = [str(BACKEND_ROOT / 'tridea.cmd')]
    if sys.platform != 'win32':
        shells = [str(BACKEND_ROOT / 'tridea')]
    else:
        # gitbash 也可能在：两个壳都试，能跑的那个必须逐字一致
        shells = [str(BACKEND_ROOT / 'tridea.cmd'), str(BACKEND_ROOT / 'tridea')]
    for shell in shells:
        if sys.platform == 'win32' and shell.endswith('tridea'):
            bash = Path(r'C:\\Program Files\\Git\\bin\\bash.exe')
            if not bash.is_file():
                continue
            proc = _run([str(bash), shell, '--help'], tmp_path, env)
        else:
            proc = _run([shell, '--help'], tmp_path, env)
        assert proc.returncode == 0, (shell, proc.stdout, proc.stderr)
        assert proc.stdout == base.stdout, (shell, proc.stdout[:400], base.stdout[:400])


def test_entry_does_not_depend_on_cwd_and_needs_no_pythonpath(clean_env):
    """入口的**机制**断言：不靠 cwd、不靠 PYTHONPATH、不改 sys.path[0] 之外的任何东西。

    直接读源码文本而不是跑子进程 —— 这条要防的是「后来者为了图省事在入口里塞
    `os.chdir()` / 写 .pth / 装 console_scripts」，那些都会把代价摊到机器配置上。
    """
    src = (BACKEND_ROOT / 'tridea.py').read_text(encoding='utf-8')
    assert 'os.chdir' not in src, '入口不许改工作目录（那会影响调用方其余命令）'
    assert 'registry' not in src and 'setx' not in src, '入口不许碰机器配置'
    assert "sys.path.insert(0, root)" in src, '入口必须自己把 backend 放进 sys.path'
    assert 'runpy.run_module' in src, '入口必须让 CLI 走与 `python -m app.cli` 相同的路径'
    # 且它**不是** console_scripts 方案（本仓无 pyproject；那条路要改 PATH 才生效）
    assert not (BACKEND_ROOT / 'pyproject.toml').exists()


# ── P1 task stats：与端点逐键深等 ────────────────────────────────────────────
def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


@pytest.fixture
def board(tmp_path_factory):
    """隔离板面：uvicorn 子进程 + 临时库（**绝不碰 127.0.0.1:8010**）。"""
    port = _free_port()
    base_url = f'http://127.0.0.1:{port}'
    db = tmp_path_factory.mktemp('cli-entry') / 'board.db'
    env = {k: v for k, v in os.environ.items() if k.upper() != 'PYTHONPATH'}
    env['TRIDEA_DB_PATH'] = str(db)
    env['PYTHONPATH'] = str(BACKEND_ROOT)
    env.pop('TRIDEA_TOKEN', None)
    server = subprocess.Popen(
        [PYTHON, '-m', 'uvicorn', 'app.main:app', '--host', '127.0.0.1', '--port', str(port),
         '--log-level', 'warning'],
        cwd=str(BACKEND_ROOT), env=env, text=True,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.time() + 30
        ready = False
        while time.time() < deadline and not ready:
            try:
                with httpx.Client(trust_env=False, timeout=2) as hc:
                    if hc.get(f'{base_url}/api/health').status_code == 200:
                        ready = True
            except httpx.HTTPError:
                time.sleep(0.3)
        assert ready, 'isolated uvicorn failed to start'
        yield {'base_url': base_url}
    finally:
        server.terminate()
        try:
            server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            server.kill()


def run_cli(board, *args, poisoned=False):
    env = {k: v for k, v in os.environ.items() if k.upper() != 'PYTHONPATH'}
    env['TRIDEA_BASE_URL'] = board['base_url']
    env.pop('TRIDEA_TOKEN', None)
    if poisoned:
        # 端到端也走毒化环境：不设这个分支，测的就是「我本机恰好干净」而已
        env['no_proxy'] = POISONED
        env['NO_PROXY'] = POISONED
    return subprocess.run(
        [PYTHON, '-m', 'app.cli', *args], cwd=str(BACKEND_ROOT), env=env,
        text=True, capture_output=True, check=False,
    )


def test_task_stats_is_key_for_key_equal_to_the_endpoint(board):
    """P1 验收：`task stats --json` 与 `GET /api/tasks/stats` **逐键深等**。

    不是「字段都在」那种软判据：直接 `==` 两个 dict。
    """
    with httpx.Client(base_url=board['base_url'], trust_env=False, timeout=10) as hc:
        raw = hc.get('/api/tasks/stats').json()
    proc = run_cli(board, 'task', 'stats', '--json', poisoned=True)
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    payload = json.loads(proc.stdout)
    assert payload == raw, (payload, raw)
    # M3（卡 00993176）：契约加了 never_doing_done（从未经过 doing 的完成卡计数）
    # P1f（老板 2026-10-05）：响应新增 stale_open —— 键集断言随之更新（本测试守的是
    # 「CLI 与端点逐键相等」，不是「键集永不变化」，所以新增键要同步这里）。
    assert set(payload) == {'by_status', 'open_total', 'unchecked_done', 'never_doing_done',
                           'stale_open', 'baseline_stale', 'criterion'}, set(payload)
    # M3 的**同源**判据也要在透传里成立（CLI 不许把新段吃掉）
    assert payload['never_doing_done'] == raw['never_doing_done'], payload['never_doing_done']


def test_task_stats_criterion_is_passed_through_verbatim(board):
    """`criterion` **原样透传、不重述**：人读输出里每一句都必须是端点那一句的逐字。

    这是「不许造第二份真相源」的机械判据：CLI 只要改写/缩写/翻译过一句，这里就红。
    """
    with httpx.Client(base_url=board['base_url'], trust_env=False, timeout=10) as hc:
        raw = hc.get('/api/tasks/stats').json()
    human = run_cli(board, 'task', 'stats', poisoned=True)
    assert human.returncode == 0, (human.stdout, human.stderr)
    for key, sentence in raw['criterion'].items():
        assert sentence in human.stdout, (key, sentence, human.stdout)
    # 而且**一个字都没被替换**：criterion 段里出现的就是端点原文
    for key in raw['criterion']:
        assert key in human.stdout, key


def test_task_stats_recent_days_reaches_the_endpoint(board):
    """`--recent-days` 真的传到端点了（用服务端回显的 recent_days 证明，不是看有没有报错）。"""
    proc = run_cli(board, 'task', 'stats', '--json', '--recent-days', '30', poisoned=True)
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    assert json.loads(proc.stdout)['unchecked_done']['recent_days'] == 30


def test_task_stats_accepts_dash_p_like_its_neighbours(board):
    """`-p` 与 `task ls` 同名同义（不发明第二套参数口径）。"""
    parser = cli.build_parser()
    short = parser.parse_args(['task', 'stats', '-p', 'abc'])
    long = parser.parse_args(['task', 'stats', '--project', 'abc'])
    assert short.project == 'abc' == long.project
    assert parser.parse_args(['task', 'stats']).recent_days is None


@pytest.mark.parametrize('out', ['json', 'human'])
def test_task_stats_pageserves_across_cwds(board, tmp_path, out):
    """端到端合流：**任意 cwd** + **毒化 no_proxy** + **不 export** ⇒ task stats 可用。

    这是本卡三件事（入口 / sanitize / stats）的唯一一处合流断言，
    也是「外部 AI 顺手用」的真实姿势。
    """
    env = {k: v for k, v in os.environ.items() if k.upper() != 'PYTHONPATH'}
    env['TRIDEA_BASE_URL'] = board['base_url']
    env['no_proxy'] = POISONED
    env['NO_PROXY'] = POISONED
    env.pop('TRIDEA_TOKEN', None)
    args = [PYTHON, str(BACKEND_ROOT / 'tridea.py'), 'task', 'stats']
    if out == 'json':
        args.append('--json')
    proc = _run(args, tmp_path, env)
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    assert proc.stderr == '', proc.stderr
    if out == 'json':
        assert 'criterion' in json.loads(proc.stdout)
    else:
        assert 'criterion' in proc.stdout


# ── 壳的环境硬化（卡 d812e319 / 2026-09-29）─────────────────────────────────
#
# 病因（Hermes 实测、Lead 复现）：调用方若带 MSYS_NO_PATHCONV=1 + MSYS2_ARG_CONV_EXCL='*'
# （Hermes 终端默认就带，作用是「别替我做路径转换」），壳算出的 POSIX 形态路径
# /x/Workspace/... 会被原样交给 Windows 原生 python.exe，而 python 不懂 ⇒ 当成 C:\e\AI\...
# ⇒ can't open file 'C:\e\AI\tridea\backend\tridea.py'（退出码 2）。
#
# 修法：exec 之前用 cygpath -w 把脚本参数转成 Windows 形态；cygpath 缺席/失败时原样保留。
# 下面三条分别钉住：毒化下能跑、干净下不回归、摘掉硬化会变红（负向对照）。


def _git_bash():
    cand = Path(r'C:\Program Files\Git\bin\bash.exe')
    return cand if cand.is_file() and os.name == 'nt' else None


def _shell_env(poisoned, base_url=None):
    env = {k: v for k, v in os.environ.items() if k.upper() != 'PYTHONPATH'}
    env.pop('TRIDEA_TOKEN', None)
    # ⚠️ **必须把 CLI 指向隔离实例**（批A 复核 2026-10-01 发现，报告 docs/taskboard/batchA-review.md）：
    #    本组用例经 bash 起 POSIX 壳跑 `policy --json`，而壳最终调 `app.cli`。
    #    修前 `_shell_env` **既不设也不 pop** `TRIDEA_BASE_URL` ⇒ 若宿主机上恰好有人 export 过它
    #    （或环境里残留），CLI 会打到**生产 :8010**；本次就因此在容器部署窗口里出了 3 个假红
    #    （httpx.RemoteProtocolError，根因是服务端正在重启，不是壳坏了）。
    #    默认值给一个**不可达**地址：即使调用方忘了传，也绝不会打到生产。
    env['TRIDEA_BASE_URL'] = base_url or 'http://127.0.0.1:1'
    if poisoned:
        env['MSYS_NO_PATHCONV'] = '1'
        env['MSYS2_ARG_CONV_EXCL'] = '*'
    else:
        env.pop('MSYS_NO_PATHCONV', None)
        env.pop('MSYS2_ARG_CONV_EXCL', None)
    return env


def test_sh_shell_survives_msys_pathconv_disabled(tmp_path, board):
    """卡片 d812e319 的本体：禁了路径转换时，POSIX 壳仍必须跑得起来。

    修前实测：exit=2 + can't open file 'C:\\e\\AI\\tridea\\backend\\tridea.py'。
    """
    bash = _git_bash()
    if bash is None:
        pytest.skip('gitbash 不在本机，无法验证 POSIX 壳')
    shell = BACKEND_ROOT / 'tridea'
    assert shell.is_file(), shell
    proc = _run([str(bash), str(shell), 'policy', '--json'],
                tmp_path, _shell_env(poisoned=True, base_url=board['base_url']))
    assert proc.returncode == 0, (proc.stdout[:400], proc.stderr[:400])
    assert 'actor' in proc.stdout or 'version' in proc.stdout, proc.stdout[:400]


def test_sh_shell_still_works_in_clean_env(tmp_path, board):
    """硬化不能把干净环境搞坏（回归面）。"""
    bash = _git_bash()
    if bash is None:
        pytest.skip('gitbash 不在本机，无法验证 POSIX 壳')
    proc = _run([str(bash), str(BACKEND_ROOT / 'tridea'), 'policy', '--json'],
                tmp_path, _shell_env(poisoned=False, base_url=board['base_url']))
    assert proc.returncode == 0, (proc.stdout[:400], proc.stderr[:400])


def test_negative_control_without_hardening_would_fail(tmp_path, board):
    """负向对照：摘掉硬化那几行，毒化环境下必须重新变红。

    没有这条，上面那条「毒化下能跑」就可能是空转 ——
    比如壳压根没用到会被转换的那个路径参数时，它当然永远绿。
    做法：复制一份壳到 tmp、摘掉 cygpath 段，证明它坏；再用原壳对照证明它是好的。
    """
    bash = _git_bash()
    if bash is None:
        pytest.skip('gitbash 不在本机，无法验证 POSIX 壳')
    src = (BACKEND_ROOT / 'tridea').read_text(encoding='utf-8')
    marker = 'command -v cygpath'
    assert marker in src, '壳里找不到硬化标记 —— 若已重构，请同步更新本用例'

    broken = tmp_path / 'tridea-broken'
    out_lines = []
    skipping = False
    for ln in src.splitlines():
        if 'if command -v cygpath' in ln:
            skipping = True
            continue
        if skipping:
            if ln.strip() == 'fi':
                skipping = False
            continue
        out_lines.append(ln)
    broken.write_text('\n'.join(out_lines) + '\n', encoding='utf-8')
    assert marker not in broken.read_text(encoding='utf-8'), '摘除失败，用例会变成空转'

    poison = _shell_env(poisoned=True, base_url=board['base_url'])
    proc = _run([str(bash), str(broken), 'policy', '--json'], tmp_path, poison)
    assert proc.returncode != 0, (
        '摘掉硬化后竟然还是绿的 —— 说明这条负向对照是空转',
        proc.stdout[:300],
    )
    assert 'No such file' in proc.stderr, proc.stderr[:300]

    ok = _run([str(bash), str(BACKEND_ROOT / 'tridea'), 'policy', '--json'], tmp_path, poison)
    assert ok.returncode == 0, (ok.stdout[:300], ok.stderr[:300])
