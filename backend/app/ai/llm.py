import asyncio
import json
import random
import re
from typing import Optional
import logging
import httpx
from openai import AsyncOpenAI, APIError, APIConnectionError
from app.config import settings
from app.no_proxy_guard import sanitize_no_proxy_env

logger = logging.getLogger(__name__)

MAX_RETRIES = 3
EMPTY_CONTENT_RETRIES = 2
_shared_http_client: httpx.AsyncClient | None = None


class EmptyLLMContentError(Exception):
    """LLM 返回了空 content(HTTP 200 但无内容,通常是 provider 瞬时故障)。"""

    def __init__(self, finish_reason: str, usage: dict):
        self.finish_reason = finish_reason or ""
        self.usage = usage or {}
        super().__init__(f"empty LLM content (finish_reason={self.finish_reason})")


def get_shared_http_client() -> httpx.AsyncClient:
    # 卡 R-20260929：本进程的 no_proxy 可能含 httpx 解析不了的形态（如 [::1]），
    # 那会让 httpx.AsyncClient(...) **在构造时就崩**：httpx.InvalidURL: Invalid port: ':1]'。
    # 调用方环境（实测 DSH 工具子进程）会注入这种值；容器里没有该变量故线上不受影响，
    # 但本地/测试环境会假红，且任何从 DSH 里跑到这里的路径会立刻崩。
    # 护栏只清**本进程**继承到的脏值，不动机器环境变量（见 app/no_proxy_guard.py）。
    sanitize_no_proxy_env()

    global _shared_http_client
    if _shared_http_client is None or _shared_http_client.is_closed:
        _shared_http_client = httpx.AsyncClient(
            proxy=None,
            timeout=httpx.Timeout(60.0, connect=10.0),
            limits=httpx.Limits(max_keepalive_connections=20, max_connections=100),
        )
    return _shared_http_client


async def close_http_client() -> None:
    global _shared_http_client
    if _shared_http_client is not None and not _shared_http_client.is_closed:
        await _shared_http_client.aclose()
    _shared_http_client = None


def _is_retryable_error(e: Exception) -> bool:
    """只有网络/连接类错误才重试, 401/403/404 等业务错误不重试。"""
    if isinstance(e, APIConnectionError):
        return True
    if isinstance(e, httpx.TimeoutException):
        return True
    if isinstance(e, httpx.ConnectError):
        return True
    if isinstance(e, httpx.RemoteProtocolError):
        return True
    if isinstance(e, httpx.NetworkError):
        return True
    # OpenAI SDK 有时会包装成 APIError 但无 status_code (连接级)
    if isinstance(e, APIError):
        code = getattr(e, "status_code", None) or getattr(e, "http_status", None)
        if code is None or code == 429 or code >= 500:
            return True
    if isinstance(e, httpx.HTTPStatusError):
        return e.response.status_code == 429 or e.response.status_code >= 500
    return False


async def _with_retry(fn, *args, **kwargs):
    """通用重试包装器: 遇连接类错误最多重试 MAX_RETRIES 次。"""
    last_exc = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            return await fn(*args, **kwargs)
        except Exception as e:
            last_exc = e
            if not _is_retryable_error(e):
                raise  # 非网络错误直接抛出
            if attempt < MAX_RETRIES:
                delay = min(2 ** (attempt - 1), 8) + random.uniform(0, 0.5)
                logger.warning(
                    f"LLM 请求失败(第{attempt}次), {delay}s 后重试: {type(e).__name__}: {e}"
                )
                await asyncio.sleep(delay)
    raise last_exc


def _salvage_partial_json(content: str) -> dict:
    """从被截断的 JSON 字符串里抢救可用的字符串字段。

    截断通常发生在 spec_markdown 这种长文本字段中间,
    正则提取已完整的字段(name/summary/tech_stack/key_features/search_queries),
    spec_markdown 单独处理(取已写出的部分,即使没闭合)。

    转义处理:用 json.loads('"' + raw + '"') 让 JSON 解析器正确处理
    \\n / \\uXXXX / \\" 等转义,避免 unicode_escape 把 UTF-8 中文当 latin-1 解码。
    """
    salvaged: dict = {}

    def _decode_str(raw: str) -> str:
        """用 JSON 解析器解码一个已提取的字符串值(处理 \\n \\u 等转义)。"""
        try:
            return json.loads('"' + raw + '"')
        except json.JSONDecodeError:
            return raw

    # 短字段:要求值有完整闭合引号
    for field in ("name", "summary"):
        m = re.search(rf'"{field}"\s*:\s*"((?:[^"\\]|\\.)*)"', content)
        if m:
            salvaged[field] = _decode_str(m.group(1))
    # spec_markdown:取引号内已写出部分(可能没闭合,取到截断处)
    md_match = re.search(r'"spec_markdown"\s*:\s*"((?:[^"\\]|\\.)*)', content, re.DOTALL)
    if md_match:
        salvaged["spec_markdown"] = _decode_str(md_match.group(1))
    # 数组字段:尝试提取已完整的(闭合 ])
    for field in ("tech_stack", "key_features", "search_queries"):
        m = re.search(rf'"{field}"\s*:\s*(\[[^\]]*\])', content)
        if m:
            try:
                salvaged[field] = json.loads(m.group(1))
            except json.JSONDecodeError:
                pass
    if "spec_markdown" not in salvaged:
        salvaged["spec_markdown"] = content  # 最后兜底:原样返回
    salvaged.setdefault("feasibility_score", 0.5)
    salvaged.setdefault("tech_stack", [])
    salvaged.setdefault("key_features", [])
    salvaged.setdefault("search_queries", [])
    return salvaged


class LLMClient:
    def __init__(
        self,
        chat_base_url: Optional[str] = None,
        chat_api_key: Optional[str] = None,
        chat_model: Optional[str] = None,
        embed_base_url: Optional[str] = None,
        embed_api_key: Optional[str] = None,
        embed_model: Optional[str] = None,
    ):
        self.chat_model = chat_model or settings.OPENAI_MODEL
        self.embed_model = embed_model or settings.EMBEDDING_MODEL

        cb = chat_base_url or settings.OPENAI_BASE_URL
        ck = chat_api_key or settings.OPENAI_API_KEY
        if ck:
            # 显式禁用代理: Windows 上 httpx 会误读系统代理设置(即使 ProxyEnable=0)
            http_client = get_shared_http_client()
            self.chat_client = AsyncOpenAI(base_url=cb, api_key=ck, http_client=http_client)
        else:
            self.chat_client = None

        self.embed_base_url = (embed_base_url or settings.OPENAI_BASE_URL).rstrip("/")
        self.embed_api_key = embed_api_key or settings.OPENAI_API_KEY

    async def ask(
        self,
        system: str,
        user: str,
        model: Optional[str] = None,
        temperature: float = 0.7,
        max_tokens: int = 4096,
    ) -> str:
        if not self.chat_client:
            return "API key not configured"
        async def _call():
            response = await self.chat_client.chat.completions.create(
                model=model or self.chat_model,
                temperature=temperature,
                max_tokens=max_tokens,
                messages=[
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
            )
            return response.choices[0].message.content or ""
        return await _with_retry(_call)

    async def ask_json(
        self,
        system: str,
        user: str,
        model: Optional[str] = None,
        temperature: float = 0.3,
        max_tokens: int = 8192,
        expect_spec_markdown: bool = False,
    ) -> dict:
        """请求并用 JSON 解析回复。

        `expect_spec_markdown`：**只有"以 spec_markdown 为契约"的调用方**（spec 生成链路）
        才该传 True。传 True 时，若回复缺少非空 `spec_markdown`，会贴上 `_empty_reason`
        哨兵供上层判错；**默认 False = 不做这个检查**（通用 JSON 语义）。

        ⚠️ 这个形参是 2026-09-26 补的：修前该检查是**无条件**的，于是 `engine/combiner.py`
        的融合结果（契约是 `{content, score_breakdown, ...}`，**没有** `spec_markdown`）
        被误判成"LLM 未配置"而整体丢弃 —— 详见该处注释与卡 `（本修对应）`。
        """
        if not self.chat_client:
            return {
                "_empty_reason": "no_client",
                "_finish_reason": "",
                "_raw_snippet": "",
                "_usage": {"input_tokens": 0, "output_tokens": 0},
            }

        async def _call():
            response = await self.chat_client.chat.completions.create(
                model=model or self.chat_model,
                temperature=temperature,
                max_tokens=max_tokens,
                response_format={"type": "json_object"},
                messages=[
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
            )
            content = response.choices[0].message.content or ""
            finish_reason = response.choices[0].finish_reason
            usage = getattr(response, "usage", None)
            usage_data = {
                "input_tokens": getattr(usage, "prompt_tokens", 0) or 0,
                "output_tokens": getattr(usage, "completion_tokens", 0) or 0,
            }
            if not content.strip():
                raise EmptyLLMContentError(finish_reason, usage_data)
            return response, content, finish_reason, usage_data

        for attempt in range(1, EMPTY_CONTENT_RETRIES + 1):
            try:
                response, content, finish_reason, usage_data = await _with_retry(_call)
                break
            except EmptyLLMContentError as exc:
                if attempt >= EMPTY_CONTENT_RETRIES:
                    logger.warning(
                        "ask_json returned empty content %s time(s), giving up "
                        "(finish_reason=%s)",
                        attempt, exc.finish_reason,
                    )
                    return {
                        "_empty_reason": "empty_content",
                        "_finish_reason": exc.finish_reason,
                        "_raw_snippet": "",
                        "_usage": exc.usage,
                    }
                delay = 1.5 * attempt
                logger.warning(
                    "ask_json returned empty content (finish_reason=%s), "
                    "retrying in %.1fs (%s/%s)",
                    exc.finish_reason, delay, attempt, EMPTY_CONTENT_RETRIES,
                )
                await asyncio.sleep(delay)

        # 截断兜底:finish_reason=length 表示被 max_tokens 截断,JSON 必然不完整
        if finish_reason == "length":
            logger.warning(
                f"ask_json truncated by max_tokens={max_tokens}, attempting field salvage"
            )
            salvaged = _salvage_partial_json(content)
            if salvaged:
                salvaged["_truncated"] = True
                salvaged["_usage"] = usage_data
                return salvaged
            return {"_truncated": True, "spec_markdown": content, "feasibility_score": 0.5,
                    "tech_stack": [], "key_features": [], "search_queries": [],
                    "_usage": usage_data}
        try:
            parsed = json.loads(content)
        except json.JSONDecodeError:
            logger.warning("ask_json returned invalid JSON, attempting field salvage")
            parsed = _salvage_partial_json(content)
            parsed["_invalid_json"] = True
        if not isinstance(parsed, dict):
            logger.warning(
                "ask_json returned non-object JSON (%s), attempting field salvage",
                type(parsed).__name__,
            )
            parsed = _salvage_partial_json(content)
            parsed["_invalid_json"] = True
        parsed["_usage"] = usage_data
        # ⚠️ **只对"以 spec_markdown 为契约的调用方"打这个哨兵**（2026-09-26 修）。
        #
        # 修前：这里无条件检查 `spec_markdown`，任何缺该字段的合法 JSON 都会被贴上
        # `_empty_reason=no_spec_markdown_field`。而 `spec_markdown` 是 **spec 生成**那条链路的字段，
        # **不是 `ask_json` 的通用契约** —— `engine/combiner.py` 的融合结果契约是
        # `{content, score_breakdown, ...}`（见 ComboGenerationResult），压根没有这个字段。
        # 后果（独立复核实测 + 生产吻合）：combiner 的哨兵闸把**已经成功的融合结果**判成
        # "LLM 没配好" 而丢弃 —— combos 表在 2026-09-10 之后再无新增，日志 74 行
        # `Auto-combo rejected ... (no_spec_markdown_field)`。
        #
        # 修法：让**契约持有者**自己声明要不要这个检查，默认**不检查**（缺省即通用 JSON 语义）。
        # 这样 spec 链路行为逐字不变（它显式传 True），而其它调用方不再被误伤。
        if expect_spec_markdown and not str(parsed.get("spec_markdown", "")).strip():
            if "error" in parsed:
                parsed["_empty_reason"] = "error_object"
                parsed["_provider_error"] = json.dumps(
                    parsed.get("error"), ensure_ascii=False
                )[:300]
            else:
                parsed["_empty_reason"] = "no_spec_markdown_field"
            parsed["_finish_reason"] = finish_reason
            parsed["_raw_snippet"] = content[:300]
            parsed["_raw_tail"] = content[-300:] if len(content) > 300 else ""
        return parsed

    def _embed_url(self) -> str:
        base = self.embed_base_url.rstrip("/")
        if base.endswith("/embeddings"):
            return base
        return f"{base}/embeddings"

    async def _embed_http(self, text: str, model: str) -> list[float]:
        url = self._embed_url()
        # v3.0: 不打 key 前缀,改打 sha1 hash 前 6 位(供排查又不泄露)
        import hashlib
        key_hash = (
            hashlib.sha1(self.embed_api_key.encode()).hexdigest()[:6]
            if self.embed_api_key
            else "(empty)"
        )
        headers = {
            "Authorization": f"Bearer {self.embed_api_key}",
            "Content-Type": "application/json",
        }
        payload = {"model": model, "input": text}
        debug_info = f"url={url} model={model} key_hash={key_hash}"
        client = get_shared_http_client()
        async def _call():
            resp = await client.post(url, json=payload, headers=headers, timeout=30)
            if resp.status_code != 200:
                try:
                    resp.raise_for_status()
                except httpx.HTTPStatusError as exc:
                    exc.add_note(debug_info)
                    raise
            return resp
        resp = await _with_retry(_call)
        data = resp.json()
        return data["data"][0]["embedding"]

    async def embed(self, text: str, model: Optional[str] = None) -> list[float]:
        if not self.embed_api_key:
            return []
        m = model or self.embed_model or self.chat_model
        return await self._embed_http(text, m)

    async def embed_batch(self, texts: list[str], model: Optional[str] = None) -> list[list[float]]:
        if not self.embed_api_key:
            return []
        m = model or self.embed_model or self.chat_model
        url = self._embed_url()
        headers = {
            "Authorization": f"Bearer {self.embed_api_key}",
            "Content-Type": "application/json",
        }
        payload = {"model": m, "input": texts, "encoding_format": "float"}
        client = get_shared_http_client()
        async def _call():
            resp = await client.post(url, json=payload, headers=headers, timeout=60)
            if resp.status_code != 200:
                resp.raise_for_status()
            return resp
        resp = await _with_retry(_call)
        data = resp.json()
        return [item["embedding"] for item in data["data"]]

    async def test_connection(self, model: Optional[str] = None, target: str = "chat") -> dict:
        model_name = model or (self.chat_model if target == "chat" else self.embed_model)
        try:
            if target == "embed":
                if not self.embed_api_key:
                    return {"success": False, "message": "嵌入 API Key 为空，请在设置页填写", "model": None}
                emb = await self._embed_http("ping", model_name)
                return {"success": True, "message": f"Embedding OK, dim={len(emb)}", "model": model_name}
            if not self.chat_client:
                return {"success": False, "message": "API key not configured", "model": None}
            response = await self.chat_client.chat.completions.create(
                model=model_name,
                temperature=0,
                max_tokens=10,
                messages=[{"role": "user", "content": "ping"}],
            )
            content = response.choices[0].message.content or ""
            return {
                "success": True,
                "message": content[:50],
                "model": response.model,
            }
        except Exception as e:
            msg = str(e) or repr(e)
            if isinstance(e, APIError):
                code = getattr(e, "status_code", None) or getattr(e, "http_status", None) or "?"
                msg = f"[{code}] {e.message}"
                if e.body:
                    body_str = str(e.body)[:500]
                    msg += f" | body={body_str}"
            return {
                "success": False,
                "message": msg,
                "model": None,
            }


def create_llm(
    chat_base_url: Optional[str] = None,
    chat_api_key: Optional[str] = None,
    chat_model: Optional[str] = None,
    embed_base_url: Optional[str] = None,
    embed_api_key: Optional[str] = None,
    embed_model: Optional[str] = None,
) -> LLMClient:
    return LLMClient(
        chat_base_url=chat_base_url,
        chat_api_key=chat_api_key,
        chat_model=chat_model,
        embed_base_url=embed_base_url,
        embed_api_key=embed_api_key,
        embed_model=embed_model,
    )
