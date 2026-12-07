import logging
import asyncio
import httpx
from abc import ABC, abstractmethod
from bs4 import BeautifulSoup

from app.no_proxy_guard import sanitize_no_proxy_env

logger = logging.getLogger("tridea.searcher")

_search_http_client: httpx.AsyncClient | None = None


def get_search_http_client() -> httpx.AsyncClient:
    # 卡 R-20260929：同 llm.py —— 毒化的 no_proxy（含 [::1]）会让 httpx 构造时就崩。
    sanitize_no_proxy_env()

    global _search_http_client
    if _search_http_client is None or _search_http_client.is_closed:
        _search_http_client = httpx.AsyncClient(
            follow_redirects=True,
            limits=httpx.Limits(max_keepalive_connections=20, max_connections=50),
        )
    return _search_http_client


async def close_search_http_client() -> None:
    global _search_http_client
    if _search_http_client is not None and not _search_http_client.is_closed:
        await _search_http_client.aclose()
    _search_http_client = None


# ============================================================
# v2.4: 搜索引擎可插拔架构
# ============================================================

class SearchEngine(ABC):
    """搜索引擎抽象基类"""
    name: str = "base"
    timeout: float = 5.0

    @abstractmethod
    async def search(self, query: str, num_results: int = 5) -> list[dict]:
        """搜索返回结果列表，失败返回空列表"""
        ...


class BingSearchEngine(SearchEngine):
    name = "bing"
    timeout = 5.0

    async def search(self, query: str, num_results: int = 5) -> list[dict]:
        results = []
        search_url = "https://www.bing.com/search"
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        }
        try:
            client = get_search_http_client()
            resp = await client.get(search_url, headers=headers, params={"q": query, "setlang": "zh-Hans"}, timeout=self.timeout)
            soup = BeautifulSoup(resp.text, "html.parser")
            for item in soup.select("li.b_algo")[:num_results]:
                title_el = item.select_one("h2 a")
                snippet_el = item.select_one(".b_caption p")
                if title_el:
                    results.append({
                        "title": title_el.get_text(strip=True),
                        "url": title_el.get("href", ""),
                        "snippet": snippet_el.get_text(strip=True) if snippet_el else "",
                    })
        except Exception as e:
            logger.warning(f"Bing search failed: {e}")
        return results


class GitHubSearchEngine(SearchEngine):
    name = "github"
    timeout = 5.0

    async def search(self, query: str, num_results: int = 5) -> list[dict]:
        results = []
        url = "https://api.github.com/search/repositories"
        headers = {"Accept": "application/vnd.github.v3+json"}
        # 可选 GitHub Token（卡 52c839ad：与 E17 的 `upstream_jobs._github_headers()` **对齐口径**）
        #
        # 修前两处口径不一致，且这一处有两个真问题：
        #   ① 用 `token <t>` 前缀，而 E17 那边是 `Bearer <t>` —— 同一个 GITHUB_TOKEN、
        #      同一类 GitHub API，两处写法不同（GitHub 两种都收，但**没有理由不一样**，
        #      而且不一致会让"照一处改另一处"的人踩坑）；
        #   ② **没 strip**：`GITHUB_TOKEN="  "`（纯空白）会被当成"有 token"，
        #      于是发出 `Authorization: token   ` ⇒ 401，而匿名本该是 60/h 可用。
        #      E17 那边用 `(os.environ.get(...) or "").strip()` + 空则不带 header 处理了这点。
        import os
        token = (os.environ.get("GITHUB_TOKEN") or "").strip()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        params = {"q": query, "sort": "stars", "per_page": min(num_results, 10)}
        try:
            client = get_search_http_client()
            resp = await client.get(url, headers=headers, params=params, timeout=self.timeout)
            if resp.status_code == 200:
                data = resp.json()
                for repo in data.get("items", [])[:num_results]:
                    results.append({
                        "title": repo.get("full_name", ""),
                        "url": repo.get("html_url", ""),
                        "snippet": repo.get("description", "") or "",
                    })
        except Exception as e:
            logger.warning(f"GitHub search failed: {e}")
        return results


class DuckDuckGoSearchEngine(SearchEngine):
    name = "duckduckgo"
    timeout = 5.0

    async def search(self, query: str, num_results: int = 5) -> list[dict]:
        results = []
        url = "https://html.duckduckgo.com/html/"
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
        }
        try:
            client = get_search_http_client()
            resp = await client.post(url, data={"q": query}, headers=headers, timeout=self.timeout)
            soup = BeautifulSoup(resp.text, "html.parser")
            for item in soup.select(".result")[:num_results]:
                title_el = item.select_one(".result__a")
                snippet_el = item.select_one(".result__snippet")
                if title_el:
                    results.append({
                        "title": title_el.get_text(strip=True),
                        "url": title_el.get("href", ""),
                        "snippet": snippet_el.get_text(strip=True) if snippet_el else "",
                    })
        except Exception as e:
            logger.warning(f"DuckDuckGo search failed: {e}")
        return results


class BaiduSearchEngine(SearchEngine):
    """百度搜索:中文搜索质量最高,补 Bing/GitHub 的中文短板"""
    name = "baidu"
    timeout = 6.0

    async def search(self, query: str, num_results: int = 5) -> list[dict]:
        results = []
        search_url = "https://www.baidu.com/s"
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Accept-Language": "zh-CN,zh;q=0.9",
        }
        params = {"wd": query, "rn": str(num_results)}
        try:
            client = get_search_http_client()
            resp = await client.get(search_url, headers=headers, params=params, timeout=self.timeout)
            soup = BeautifulSoup(resp.text, "html.parser")
            # 百度结果块:div.result / div.c-container
            for item in soup.select("div.result, div.c-container")[:num_results]:
                title_el = item.select_one("h3 a")
                snippet_el = item.select_one(".c-abstract, [class*='content-right']")
                if title_el:
                    results.append({
                        "title": title_el.get_text(strip=True),
                        "url": title_el.get("href", ""),
                        "snippet": snippet_el.get_text(strip=True) if snippet_el else "",
                    })
        except Exception as e:
            logger.warning(f"Baidu search failed: {e}")
        return results


class WikipediaApiEngine(SearchEngine):
    """Wikipedia API:验证概念/术语是否真实存在(中英双站)。
    无 key、官方 API、稳定。补"概念存在性"维度。"""
    name = "wikipedia"
    timeout = 5.0

    async def search(self, query: str, num_results: int = 5) -> list[dict]:
        results: list[dict] = []
        # 中英双站各搜一次,合并结果
        for lang in ["zh", "en"]:
            url = f"https://{lang}.wikipedia.org/w/api.php"
            params = {
                "action": "query",
                "list": "search",
                "srsearch": query,
                "srlimit": str(min(num_results, 3)),
                "format": "json",
            }
            try:
                client = get_search_http_client()
                resp = await client.get(url, params=params, headers={"Accept": "application/json"}, timeout=self.timeout)
                if resp.status_code != 200:
                    continue
                data = resp.json()
                for item in data.get("query", {}).get("search", []):
                    title = item.get("title", "")
                    snippet = BeautifulSoup(item.get("snippet", ""), "html.parser").get_text(strip=True)
                    results.append({
                        "title": f"[{lang}] {title}",
                        "url": f"https://{lang}.wikipedia.org/wiki/{title.replace(' ', '_')}",
                        "snippet": snippet,
                    })
            except Exception as e:
                logger.warning(f"Wikipedia ({lang}) search failed: {e}")
                continue
        return results[:num_results]


# 引擎注册表
_ENGINE_REGISTRY: dict[str, type[SearchEngine]] = {
    "github": GitHubSearchEngine,
    "bing": BingSearchEngine,
    "duckduckgo": DuckDuckGoSearchEngine,
    "baidu": BaiduSearchEngine,
    "wikipedia": WikipediaApiEngine,
}


def get_search_engine(name: str) -> SearchEngine:
    cls = _ENGINE_REGISTRY.get(name)
    if not cls:
        raise ValueError(f"Unknown search engine: {name}")
    return cls()


# ============================================================
# 搜索入口（串行降级）
# ============================================================

async def search_web(query: str, num_results: int = 5) -> dict:
    """遍历用户启用的搜索引擎，取第一个有效结果（串行降级）。

    Returns:
        {"results": list[dict], "engine": str}
    """
    from app.config import get_enabled_search_engines
    enabled = get_enabled_search_engines()
    if not enabled:
        return {"results": [], "engine": "none", "status": "unavailable"}

    for engine_name in enabled:
        try:
            engine = get_search_engine(engine_name)
            results = await engine.search(query, num_results)
            if results:
                return {"results": results, "engine": engine_name, "status": "verified"}
        except Exception as e:
            logger.warning(f"Search engine {engine_name} failed: {e}")
            continue
    return {"results": [], "engine": "none", "status": "no_results"}


# ============================================================
# 技术栈包验证(v2.7:多 registry + 别名归一化 + 模糊搜索)
# ============================================================

_REGISTRY_ALIASES: dict[str, set[str]] = {
    "npm": {"npm", "npmjs", "npmjs.org", "node", "nodejs"},
    "pypi": {"pypi", "pypi.org", "pip", "python"},
    "crates": {"crates", "crates.io", "cargo", "rust", "crate"},
    "hf": {"hf", "huggingface", "hugging face", "huggingface.co"},
    "go": {"go", "golang", "go module", "go-module"},
    "maven": {"maven", "maven central", "java", "jvm"},
    "rubygems": {"rubygems", "rubygems.org", "gem", "ruby"},
    "builtin": {"builtin", "built-in", "built in", "system", "stdlib", "内置", "系统库"},
}


def normalize_registry(value) -> str:
    """把 LLM 写的 registry 别名归一化为标准值;无法识别返回原串小写。"""
    if not value:
        return ""
    v = str(value).strip().lower().rstrip("/")
    for canonical, aliases in _REGISTRY_ALIASES.items():
        if v == canonical or v in aliases:
            return canonical
    return v


def _fuzzy_match(query: str, candidate: str) -> bool:
    """宽松匹配:归一化(去非字母数字)后一方包含另一方;query 过短时要求完全相等。"""
    def norm(s: str) -> str:
        return "".join(ch for ch in s.lower() if ch.isalnum())
    q, c = norm(query), norm(candidate)
    if not q or not c:
        return False
    if len(q) <= 3:
        return q == c
    return q in c or c in q


async def _registry_exists(name: str, registry: str) -> bool | None:
    """探测包/库/模型是否存在。True/False 表示结论;None 表示无法验证。"""
    if registry == "builtin":
        return True
    client = get_search_http_client()
    if registry == "npm":
        try:
            resp = await client.get(f"https://registry.npmjs.org/{name}", timeout=5.0)
            if resp.status_code == 200:
                return True
            resp = await client.get(
                "https://registry.npmjs.org/-/v1/search",
                params={"text": name, "size": 5}, timeout=5.0,
            )
            if resp.status_code != 200:
                return False
            for obj in resp.json().get("objects", []):
                if _fuzzy_match(name, obj.get("package", {}).get("name", "")):
                    return True
            return False
        except Exception:
            return None
    if registry == "pypi":
        try:
            resp = await client.get(f"https://pypi.org/pypi/{name}/json", timeout=5.0)
            return resp.status_code == 200
        except Exception:
            return None
    if registry == "crates":
        try:
            headers = {"User-Agent": "tridea-verifier/2.7"}
            resp = await client.get(f"https://crates.io/api/v1/crates/{name}", headers=headers, timeout=5.0)
            if resp.status_code == 200:
                return True
            resp = await client.get(
                "https://crates.io/api/v1/crates",
                params={"q": name, "per_page": 5}, headers=headers, timeout=5.0,
            )
            if resp.status_code != 200:
                return False
            for c in resp.json().get("crates", []):
                if _fuzzy_match(name, c.get("name", "")):
                    return True
            return False
        except Exception:
            return None
    if registry == "hf":
        try:
            resp = await client.get(f"https://huggingface.co/api/models/{name}", timeout=5.0)
            if resp.status_code == 200:
                return True
            resp = await client.get(
                "https://huggingface.co/api/models",
                params={"search": name, "limit": 5}, timeout=5.0,
            )
            if resp.status_code != 200:
                return False
            for m in resp.json():
                if _fuzzy_match(name, m.get("id", "")):
                    return True
            return False
        except Exception:
            return None
    if registry == "go":
        try:
            resp = await client.get(f"https://proxy.golang.org/{name}/@latest", timeout=5.0)
            return resp.status_code == 200
        except Exception:
            return None
    if registry == "maven":
        try:
            resp = await client.get(
                "https://search.maven.org/solrsearch/select",
                params={"q": f'a:"{name}"', "rows": 1}, timeout=5.0,
            )
            if resp.status_code != 200:
                return None
            return int(resp.json().get("response", {}).get("numFound", 0) or 0) > 0
        except Exception:
            return None
    if registry == "rubygems":
        try:
            resp = await client.get(f"https://rubygems.org/api/v1/gems/{name}.json", timeout=5.0)
            if resp.status_code == 200:
                return True
            resp = await client.get(
                "https://rubygems.org/api/v1/search.json",
                params={"query": name}, timeout=5.0,
            )
            if resp.status_code != 200:
                return False
            for g in resp.json():
                if _fuzzy_match(name, g.get("name", "")):
                    return True
            return False
        except Exception:
            return None
    return None  # 未知 registry → 未验证,交给搜索证据合并兜底


async def verify_package_exists(package_name: str, registry: str = "npm") -> bool:
    """验证 npm/pypi 包是否真实存在(外部概念验证用的轻量入口)。"""
    registry = normalize_registry(registry)
    if registry not in {"npm", "pypi"}:
        return False
    exists = await _registry_exists(package_name, registry)
    return bool(exists)


async def verify_tech_stack(tech_packages: list[dict]) -> dict:
    """并行验证技术栈包是否存在
    tech_packages: [{"name": "fastapi", "registry": "pypi"}, ...]
    registry 支持: npm / pypi / crates / hf / go / maven / rubygems / builtin
    """
    if not tech_packages:
        return {"total": 0, "verified": 0, "ratio": 0.0, "details": []}

    async def check_one(pkg):
        if not isinstance(pkg, dict) or not str(pkg.get("name", "")).strip():
            return {"name": "未命名技术项", "exists": False, "registry": "", "method": "invalid"}
        name = str(pkg["name"]).strip()
        registry = normalize_registry(pkg.get("registry"))
        if registry == "builtin":
            return {"name": name, "exists": True, "registry": "builtin", "method": "builtin"}
        if registry in {"npm", "pypi", "crates", "hf", "go", "maven", "rubygems"}:
            exists = await _registry_exists(name, registry)
            return {"name": name, "exists": exists, "registry": registry, "method": "registry"}
        return {"name": name, "exists": None, "registry": registry, "method": "unresolved"}

    results = await asyncio.gather(*[check_one(p) for p in tech_packages])

    verifiable = [r for r in results if r["exists"] is not None]
    verified_count = sum(1 for r in verifiable if r["exists"])
    return {
        "total": len(results),
        "verified": verified_count,
        "ratio": verified_count / max(len(verifiable), 1),
        "details": results,
    }


# ============================================================
# 可行性验证（改造：search_web 返回 dict，显式标记 search_available）
# ============================================================

async def verify_feasibility(
    query: str, tech_stack: str = "", feature_description: str = ""
) -> dict:
    """用已构造好的 query 搜索并打分。

    v2.6 改造:query 由 LLM 在 agentic 循环中规划(中英双语、按功能语义),
    本函数只负责执行搜索 + 关键词命中打分,不再自己拼 query。
    tech_stack / feature_description 参数保留用于兼容,但不再参与 query 构造。

    关键词命中双语化:中文结果命中"库/包/教程/文档"也算分。
    """
    search_response = await search_web(query)
    search_results = search_response["results"]
    search_engine = search_response["engine"]
    search_status = search_response.get("status", "verified" if search_results else "no_results")

    if not search_results:
        return {
            "feasibility_score": 0.5,  # 中性,不惩罚(可能只是网络问题)
            "search_available": False,
            "search_status": search_status,
            "search_engine": "none",
            "has_library": False,
            "has_tutorial": False,
            "sources": [],
            "search_results": [],
            "details": [],
        }

    # 关键词双语化:英文 + 中文
    library_kws = ["library", "package", "npm", "pip", "install", "github",
                   "库", "包", "安装", "开源", "框架", "sdk"]
    tutorial_kws = ["tutorial", "guide", "how to", "example", "docs", "documentation",
                    "教程", "指南", "示例", "文档", "用法", "实战"]

    has_library = False
    has_tutorial = False
    sources = []

    for r in search_results:
        snippet = r.get("snippet", "").lower()
        title = r.get("title", "").lower()
        if any(kw in snippet or kw in title for kw in library_kws):
            has_library = True
        if any(kw in snippet or kw in title for kw in tutorial_kws):
            has_tutorial = True
        sources.append(r["url"])

    score = 0.0
    if has_library:
        score += 0.5
    if has_tutorial:
        score += 0.3
    if len(search_results) >= 3:
        score += 0.2

    return {
        "feasibility_score": min(score, 1.0),
        "search_available": True,
        "search_status": "verified",
        "search_engine": search_engine,
        "has_library": has_library,
        "has_tutorial": has_tutorial,
        "sources": sources[:5],
        "search_results": search_results,
        "details": [],
    }
