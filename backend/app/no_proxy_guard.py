"""no_proxy 环境护栏 —— 滤掉 httpx 解析不了的形态（`[::1]` 等）。

## 为什么需要它

调用方（实测：DSH 的工具子进程）会把 `no_proxy` 设成含 `[::1]` 的值，而 httpx 0.28.1
**在构造客户端时**就崩：

    httpx.InvalidURL: Invalid port: ':1]'

注意**机器级 `NO_PROXY` 是正确的**（注册表 `HKCU` 下的 `Environment` = `localhost,127.0.0.1`），
污染只发生在**调用方子进程**里。

## 使用方式

在任何**构造 httpx.Client / AsyncClient 之前**调用一次 `sanitize_no_proxy_env()` 即可：

    from app.no_proxy_guard import sanitize_no_proxy_env
    sanitize_no_proxy_env()

三条边界（`sanitize_no_proxy_env` 的 docstring 里有完整说明）：
  · 只滤 httpx **解析不了**的项，合法项一律保留；
  · 失败时**一个字节都不改** env（宁可退回旧行为）；
  · 原地改写、不新增/不删除变量。

## 它**不**改什么

不动机器 PATH、不改机器环境变量、不改 DSH 代码 —— 只清**本进程**继承到的脏值。
（老板 2026-09-22 拍板的 A 方案：一切都是**调用侧**的自我防护。）

## 来源

本模块自 `app/cli.py` **原样抽出**（卡 R-20260929）：同一份实现原先只护着 CLI，
而 `app/ai/llm.py` 与 `app/ai/searcher.py` 的模块级 httpx 客户端同样会被打崩
（实测 5 例假红在 pristine HEAD 上也红，与 CLI 那批无关）。
抽成共享模块后**只有一份判据**，避免两处各写一份必然漂移。
"""
from __future__ import annotations

import json
import os
import sys
from collections import Counter


_NO_PROXY_VARS = ('no_proxy', 'NO_PROXY')

#: '*' 的语义是「忽略所有代理」—— get_environment_proxies 撞到它**立刻 return {}**，
#: 而 httpx 是按**顺序**扫这个列表的（不按名字解析）⇒ 排在 '*' **前面**的项其实一条都没被消费。
#: 判据用那份顺序语义复刻，见 _no_proxy_dropped。
_NO_PROXY_STAR = '*'


def _fault_probe() -> dict:
    """漂移探针（测试专用入口）。

    用法：`python -c "import sys;sys.path.insert(0,'backend');import json;from app.cli import _fault_probe;print(json.dumps(_fault_probe()))" <item>`

    回答一个问题：**本版本 httpx 到底会被 no_proxy 的哪些形态搞崩** —— 用 httpx 自己的
    get_environment_proxies() + URLPattern 实测，而不是我们自己那份派生判据。

    为什么必须有它（本卡最有价值的一条防线）：
      _no_proxy_item_ok 是**复刻** httpx 的分支守卫写出来的，复刻会漂移 —— httpx 哪天把
      某个形态挪出 else 分支（或新增一支），复刻那份就会**静默滤错**；而「静默」正是本卡
      要消灭的东西。守门用例拿本函数当真值源逐项比对：两边不一致 => 用例红在「我们想错了」，
      而不是让 CLI 悄悄改坏用户环境。

    ⚠️ **每项都要单开一个进程探**：URLPattern 带 lru_cache，同一进程里探第二个形态相同的
    坏项会复用缓存结果（实测：探完 [::1] 之后紧跟探 192.0.2.0/8 会被误判成「崩」，反过来
    又会被误判成「好」）。所以本函数只探一项，由调用方每项起一个进程。

    ⚠️ 探针会**临时改 os.environ**（httpx 的读取例程只认 env），finally 逐字还原；
    这是进程内、可逆的，且探针本来就是给一次性子进程用的。
    """
    import sys as _sys

    from httpx._utils import URLPattern, get_environment_proxies

    # 最后一位参数 = 待探的项：`python -c "…" ITEM` 与 `python probe.py ITEM` 两种调用都成立。
    item = _sys.argv[-1] if len(_sys.argv) > 1 else ""
    saved = {k: os.environ.get(k) for k in _NO_PROXY_VARS}
    detail = ""
    try:
        for name in _NO_PROXY_VARS:
            os.environ[name] = item
        mounts = get_environment_proxies()
        for key in mounts:
            try:
                URLPattern(key)
            except Exception as exc:  # noqa: BLE001 —— 崩了就是崩了，照说
                detail = f"{type(exc).__name__}: {exc}"
                break
    finally:
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
    return {"item": item, "httpx": "crash" if detail else "ok", "detail": detail}


def _restore_env(name: str, value: str) -> bool:
    """把单个环境变量恢复成原值；成功 True。**不抛异常**（回滚路径必须能走完）。"""
    try:
        os.environ[name] = value
        return True
    except Exception:  # noqa: BLE001
        return False


def _no_proxy_dropped(items: list[str], no_proxy_forbidden: bool = False) -> list[str]:
    """算出该滤掉哪些项（**纯计算、不碰 env、不 print**）—— sanitize 的真正判据。

    ⚠️ 这里**不能**写成「含 ':' 就交给 URLPattern」那种简版判据（第一版就是，实测翻车）：
    简版把**合法的** `::1`（纯 IPv6 回环，走 httpx 的 is_ipv6_hostname 分支，处理得好好的）
    也一起滤掉了 —— 连同它的 `[::1]` 邻居一起消失，等于**静默改变一台正常机器的回环豁免面**。
    合法项被误伤比不修更坏：调用方看不出少了什么，只会在某天发现 IPv6 回环走了代理。

    判据**逐行对齐** httpx._utils.get_environment_proxies 的 else 分支（唯一崩点就在它的
    `mounts[f'all://*{hostname}']` 那个 else 里），但**不 import 它**（原因：
    同进程会撞上 URLPattern 的 lru_cache；主路径也不探真实 mount，因为探真实 mount 等于
    把本机的 HTTP_PROXY/HTTPS_PROXY/ALL_PROXY 一起带进 catch-all 的构造过程）。
    对齐点由守门用例盯着（tests/test_cli_entry_and_sanitize.py 里的漂移探测）：
    **httpx 新版把某个合法形态挪出 else 分支时，那条用例会红，而不是让 CLI 悄悄滤错。**

    顺序语义：

      · '*' => 后面（含自己）都不再被消费 ⇒ 全部保留；
      · 重复出现的项按**首次出现**的位置判（httpx 的循环在第一次撞上坏项时就抛了，
        排在它后面的项根本没被消费）。
    """
    seen: set[str] = set()
    dropped: list[str] = []
    for idx, it in enumerate(items):
        if _NO_PROXY_STAR in items[: idx + 1]:
            break            # '*' 在前（或就是它）=> httpx 已 return {}，后续不再消费
        if it in seen:
            continue         # 重复项：只在首次出现的位置判一次
        if _no_proxy_item_ok(it, no_proxy_forbidden=no_proxy_forbidden):
            continue
        seen.add(it)
        dropped.append(it)
    return dropped


def _no_proxy_item_ok(item: str, no_proxy_forbidden: bool = False) -> bool:
    """单个项：httpx 消费它会不会崩。True = 放行。

    这是 _no_proxy_dropped 的判据本体，**逐行对应** httpx 0.28.1 的 else 分支守卫
    （`if '://' ... elif is_ipv4_hostname ... elif is_ipv6_hostname ... elif == 'localhost'
    ... else: all://*<item>`）：

      · 含 '://'          => httpx 直接把它当 pattern（**不补前缀**）
      · is_ipv4_hostname  => 走 'all://<item>'
      · is_ipv6_hostname  => 走 'all://[<item>]'
      · 'localhost'       => 走 'all://<item>'
      · 其余              => 走 'all://*<item>'   <- **只有这一类会崩**

    顺带说明 `no_proxy_forbidden`：CVE-2022-32149 补丁后，CGI/WSGI 环境（变量名以
    `REQUEST_METHOD` 开头）里 urllib 会把 no_proxy **整个屏蔽**（返回空串）⇒ 那不是
    「httpx 解析不了」，是「根本不会进解析」。看清这一点是为了不被假绿骗到，
    不是为了让 CLI 在那种环境下多滤什么。
    """
    if no_proxy_forbidden:
        return True          # 被屏蔽 => 根本不会被消费 => 不会崩
    if '://' in item:
        return _pattern_ok(item)
    from httpx._utils import is_ipv4_hostname, is_ipv6_hostname
    if is_ipv4_hostname(item):
        return _pattern_ok(f'all://{item}')
    if is_ipv6_hostname(item):
        return _pattern_ok(f'all://[{item}]')
    if item.lower() == 'localhost':
        return _pattern_ok(f'all://{item}')
    return _pattern_ok(f'all://*{item}')


def _pattern_ok(pattern: str) -> bool:
    """httpx 的 URLPattern 能不能吃下这个 pattern。**只用于纯计算路径**（不碰 env）。

    注意作用域：本函数只在 sanitize 的判据里用（纯计算路径，不碰 env）。
    真值对照走 `_fault_probe`（它才需要真跑 httpx 的 env 读取例程）。
    """
    from httpx._utils import URLPattern
    try:
        URLPattern(pattern)
        return True
    except Exception:  # noqa: BLE001 —— 任何解析异常都算 httpx 吃不下
        return False


def sanitize_no_proxy_env() -> dict:
    """把 env 里 httpx 解析不了的 no_proxy 项滤掉（**就地改 os.environ**）。

    返回一份**只作返回值、任何路径都不打印**的报告（行为可测，且不产生噪声）：

        {'changed': bool,
         'variables': {'NO_PROXY': {'before': 4, 'after': 3, 'dropped': ['[::1]']}},
         'error': None}

    （`variables` 按**实际被改写的那个名字**出现；Windows 上两个名字同一个槽 ⇒ 只有一条。）

    ⚠️ 'dropped' 只是**返回值**（给测试与调试用），本函数**不 print / 不 log / 不写文件**
    —— 调用方若把它日志出去，等于自己把环境细节打出去（有测试钉住「零输出」）。

    三条边界（缺一不可）：
      · **只滤 httpx 解析不了的项**；合法项一律保留（'localhost' / '127.0.0.1' /
        '192.0.2.0/8' / '::1' / '*' / '*.foo.com' …）—— 见 _no_proxy_item_ok；
      · **失败时一个字节都不改 env**（探测/清理出错就原样放行，宁可退回今天的行为）：
        先**全部算完**（纯计算、无副作用），再统一落笔；落笔途中若仍抛异常则**回滚**；
      · **原地改写、不新增/不删除变量**（大小写形态原样保留）。

    （`variables` 按**env 里真实的键名**记账 —— Windows 上两个拼写是同一个变量，只出现一条。）
    """
    report: dict = {'changed': False, 'variables': {}, 'error': None}
    originals: dict[str, str] = {}
    #: 已经**落笔**的名字（快照是「打算改的」，两者不是一回事，尤其 Windows 上）——
    #: 必须在 try 之外初始化：异常可能发生在落笔之前的任何一步（实测撞到 UnboundLocalError）。
    applied: list[str] = []
    try:
        forbidden = os.environ.get('REQUEST_METHOD') is not None
        # ⚠️ **按 env 里真实存在的键**遍历（不是按 `_NO_PROXY_VARS` 那两个字面量）：
        # Windows 的 os.environ 键大小写不敏感且会**归一到首次使用的拼写**（实测：无论用
        # `no_proxy` / `NO_PROXY` / `No_Proxy` 哪个名字赋值，遍历时都只看得见一个 `NO_PROXY`；
        # 两个都赋过值时更是只剩一个槽、后写的赢）。若按字面量遍历，Windows 上会拿到**同一份**
        # 值算两遍、报告里出现两条「改了两个变量」，而现实只有一个 —— 报告比现实更热闹，
        # 就是又一处小小的谎报。POSIX 上两个名字是两个真变量，遍历同样如实给出两个。
        # 只读 `items()` / `get()`（不写、不删、不依赖 `in` —— 被测路径要能在最小接口的替身上跑）。
        real_names = sorted(k for k, _ in os.environ.items() if k.upper() == 'NO_PROXY')
        updates: dict[str, str] = {}
        for name in real_names:
            raw = os.environ.get(name)
            if raw is None:
                continue
            items = [t.strip() for t in raw.split(',')]
            dropped = _no_proxy_dropped(items, no_proxy_forbidden=forbidden)
            if not dropped:
                continue         # 干净 => 不写回同一个值（避免无谓的 env 扰动）
            drop_set = Counter(dropped)
            kept = []
            for it in items:
                if drop_set[it] > 0:
                    drop_set[it] -= 1
                    continue
                kept.append(it)
            report['variables'][name] = {
                'before': len(items),
                'after': len(kept),
                'dropped': dropped,
            }
            updates[name] = ','.join(kept)
        # 落笔前先把**将要改动的**几个名字全部拍快照（不是逐个别拍）：
        # 回滚时才知道要把谁恢复成什么，哪怕写第一个就炸。
        for name in updates:
            originals[name] = os.environ[name]
        # ⚠️ applied 记的是「**已经落笔**的名字」，与 originals（打算改的）不是一回事：
        # env 的键在 Windows 上大小写不敏感，`updates` 里两个名字可能压在**同一个槽**上，
        # 于是『拍完快照、一次都还没写』与『写过同一个槽』在事后**无法区分**
        # ⇒ 不回滚没写过的名字。
        # 实测踩到（本卡自己的守卫用例当场抓的）：不加这个集合，一次**写入前**的普通异常
        # （比如快照那步）会让回滚把 env 写一遍；若回滚恰好也失败，就把一个只读场景
        # 谎报成 rollback_failed。
        for name, value in updates.items():   # <- 全部算完才落笔
            os.environ[name] = value
            applied.append(name)
        report['changed'] = bool(updates)
    except Exception as exc:  # noqa: BLE001 —— 出错 = 整段放行（含回滚），绝不半改
        # ⚠️ 回滚**也可能失败**（写入路径本身坏了）。这里不假设它成功：
        # 逐个 try、如实记账，并把结果写进 error 文案。
        # 实测教训（第一版）：回滚循环对『每次都失败』的注入是无效的 —— 它自己也会炸，
        # 结果是 env 里 [::1] **已被滤掉**，而报告写着 changed=False / 无异常 ⇒ 静默半改。
        # 所以边界不是「保证不改」，而是「**改不了就绝不声称没改**」：
        # 回滚不全时 error 里明确带 rollback_failed，调用方/测试都能看见。
        failed = [name for name in applied if not _restore_env(name, originals[name])]
        note = f'{type(exc).__name__}: {exc}'
        if failed:
            note += f' (rollback_failed: {",".join(failed)})'
        return {'changed': False, 'variables': {}, 'error': note}
    return report

# ---------------------------------------------------------------------------
# 配置：读 %LOCALAPPDATA%/Tridea/agent.json（base_url + token），env 覆盖
# ---------------------------------------------------------------------------
