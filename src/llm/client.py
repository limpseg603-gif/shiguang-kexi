"""大模型客户端 —— 统一出口，纯 httpx（不依赖 openai SDK）。

## 为什么自己写而不是用 openai SDK

项目要「离线可跑、依赖最小」，且两家提供方（DeepSeek / Kimi）都兼容
OpenAI 的 ``/chat/completions`` 协议。一个 100 行的 httpx 封装足够，
换来的是：启动不加载 SDK、失败可精确归因、超时/重试策略自己掌握。

## 两条纪律

1. **没有 Key 就抛错**，绝不返回假内容。调用方（如 ``ResultValidator``）
   据此把结论标成「未经验证」，而不是编一个「✅ 已达成」。
2. **JSON 解析失败也抛错**，并把原文片段带进异常 —— 让「模型没按格式输出」
   与「我们解析写错了」在日志里一眼可分。

## 调用约定

``chat(messages, ...)``          → ``{"content": str, "model": str, ...}``
``chat_json(messages, json_schema, ...)`` → 已解析的 Python 对象

两者都把 ``messages`` 作为第一个位置参数 —— 测试用 ``monkeypatch`` 替换整个
方法时按这个签名替换，因此签名不可随意改动。
"""

from __future__ import annotations

import json
import re
from typing import Any, Optional

import httpx
from loguru import logger

from src.config import settings
from src.llm.schemas import ModelProvider

__all__ = ["LLMClient", "LLMError", "LLMUnavailable", "llm_client"]


class LLMError(RuntimeError):
    """大模型调用失败（网络 / 协议 / 解析）。"""


class LLMUnavailable(LLMError):
    """提供方不可用：未配置 Key、鉴权失败、持续 5xx。

    单独分类是为了让上层能区分「重试可能有用」（LLMError）与
    「现在怎么试都没用，应降级为未经验证」（LLMUnavailable）。
    """


#: 默认超时（秒）。教案/习题生成属于长输出，给足 60 秒。
DEFAULT_TIMEOUT = 60.0

#: 需要重试的 HTTP 状态码
_RETRY_STATUS = {429, 500, 502, 503, 504}

#: 任意语言的围栏都剥（模型偶尔给 ```python / ```JSON / ```），不限于 json
_FENCE_RE = re.compile(r"```[A-Za-z0-9_+-]*\s*(.*?)```", re.S)
#: 兜底：从文本里截出最外层的 {...} 或 [...] 片段
_JSON_OBJECT_RE = re.compile(r"[\{\[]")


def _balanced_slice(text: str, start: int) -> str | None:
    """从 ``start`` 处的 ``{``/``[`` 起按**括号配对**截出完整片段（跳过字符串与转义）。

    不能用「第一个 { 到最后一个 }」：模型常把代码块放在 JSON 前面，代码里的 {} 会被
    误当成边界（2026-10-25 实测踩到，报错信息是一段 Java 代码）。
    """
    pairs = {"{": "}", "[": "]"}
    stack = [text[start]]
    in_str = False
    esc = False
    for i in range(start + 1, len(text)):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in pairs:
            stack.append(ch)
        elif ch in "}]":
            if stack and pairs[stack[-1]] == ch:
                stack.pop()
                if not stack:
                    return text[start : i + 1]
    return None


def _strip_fence(text: str) -> str:
    """尽力从模型输出里取出一段**可解析**的 JSON（原文不改内容）。

    顺序：① 整段就是 JSON；② 剥掉任意语言的 ``` 围栏后再试；③ 对原文逐起点做
    括号配对截取，返回第一个 ``json.loads`` 成功的片段。都不行则原样返回，
    交给调用方抛「无法解析」—— 不静默编造。
    """
    raw = (text or "").strip()
    if not raw:
        return raw

    def _try(value: str) -> str | None:
        try:
            json.loads(value)
            return value
        except json.JSONDecodeError:
            return None

    direct = _try(raw)
    if direct:
        return direct

    fenced = _FENCE_RE.search(raw)
    if fenced:
        inner = fenced.group(1).strip()
        if _try(inner):
            return inner

    # 逐个候选起点配对 + 可解析性验证；**取最长者**。
    # 为什么不取"第一个能解析的"：代码里的 [] / {} 也是合法 JSON，
    # 先命中就会把 `a[]` 当成结果（实测过一次，取到空数组）。
    best: str | None = None
    for hit in _JSON_OBJECT_RE.finditer(raw):
        candidate = _balanced_slice(raw, hit.start())
        if not candidate or len(candidate) <= 3:
            continue
        if _try(candidate) and (best is None or len(candidate) > len(best)):
            best = candidate
    return best or raw


class LLMClient:
    """DeepSeek / Kimi 的统一异步客户端。"""

    def __init__(self) -> None:
        self._client: Optional[httpx.AsyncClient] = None

    # ── 提供方参数 ──

    @staticmethod
    def _resolve(provider: Optional[ModelProvider | str], model: Optional[str]) -> dict[str, str]:
        """把 (provider, model) 归一成 (base_url, api_key, model)。"""
        try:
            prov = provider if isinstance(provider, ModelProvider) else ModelProvider(provider or "deepseek")
        except ValueError as exc:
            raise LLMUnavailable(f"未知的模型提供方: {provider!r}") from exc

        if prov is ModelProvider.KIMI:
            kimi_model = (getattr(settings, "kimi_model", "") or "").strip()
            usable = (
                bool((settings.kimi_api_key or "").strip())
                and bool((settings.kimi_base_url or "").strip())
                and bool(kimi_model)
                and bool(getattr(settings, "kimi_enabled", False))
            )
            if not usable:
                # 显式回落：Kimi 未启用 / 未配模型名 / 无 Key 时改用 DeepSeek 的复杂推理模型。
                # **不静默** —— 打一条说明，避免"以为在跑 Kimi，其实在跑 DeepSeek"。
                # 2026-10-25 实测：此前把 complex_llm_model 当 Kimi 模型名发出去，
                # Moonshot 直接 404（"Not found the model deepseek-v4-pro"），
                # 连带工作台的"生成自测练习"整条链失败。
                logger.info(
                    "Kimi 不可用（KIMI_ENABLED/kimi_model/kimi_api_key 未齐备），"
                    f"本次改用 DeepSeek：{settings.complex_llm_model}"
                )
                key = (settings.deepseek_api_key or "").strip()
                base = (settings.deepseek_base_url or "").strip().rstrip("/")
                default_model = settings.complex_llm_model
                label = "DeepSeek（Kimi 回落）"
            else:
                key = (settings.kimi_api_key or "").strip()
                base = (settings.kimi_base_url or "").strip().rstrip("/")
                default_model = kimi_model
                label = "Kimi"
        else:
            key = (settings.deepseek_api_key or "").strip()
            base = (settings.deepseek_base_url or "").strip().rstrip("/")
            default_model = settings.default_llm_model
            label = "DeepSeek"

        if not key:
            raise LLMUnavailable(
                f"{label} 未配置 API Key（DEEPSEEK_API_KEY / KIMI_API_KEY），无法调用大模型"
            )
        if not base:
            raise LLMUnavailable(f"{label} 未配置 base_url，无法调用大模型")
        return {"base_url": base, "api_key": key, "model": model or default_model}

    # ── 传输层 ──

    async def _client_or_create(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(timeout=DEFAULT_TIMEOUT)
        return self._client

    async def aclose(self) -> None:
        """关闭底层连接（应用 shutdown 时调用）。"""
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
        self._client = None

    async def _post(
        self,
        *,
        messages: list[dict[str, Any]],
        provider: Optional[ModelProvider | str],
        model: Optional[str],
        temperature: float,
        max_tokens: int,
        json_mode: bool,
        retries: int = 2,
    ) -> dict[str, Any]:
        cfg = self._resolve(provider, model)
        payload: dict[str, Any] = {
            "model": cfg["model"],
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "stream": False,
        }
        if json_mode:
            # 两家都支持 response_format；万一某版本不支持，下面的解析兜底仍然有效
            payload["response_format"] = {"type": "json_object"}

        url = f"{cfg['base_url']}/chat/completions"
        headers = {
            "Authorization": f"Bearer {cfg['api_key']}",
            "Content-Type": "application/json",
        }

        last_error: Optional[Exception] = None
        budget_bumped = False
        for attempt in range(retries + 1):
            try:
                client = await self._client_or_create()
                resp = await client.post(url, json=payload, headers=headers)
            except httpx.HTTPError as exc:
                last_error = exc
                if attempt >= retries:
                    raise LLMError(f"大模型请求失败（网络）：{exc}") from exc
                logger.warning(f"大模型网络异常，重试 {attempt + 1}/{retries}：{exc}")
                continue

            if resp.status_code in _RETRY_STATUS and attempt < retries:
                logger.warning(
                    f"大模型返回 {resp.status_code}，重试 {attempt + 1}/{retries}"
                )
                last_error = LLMError(f"HTTP {resp.status_code}")
                continue

            if resp.status_code == 401 or resp.status_code == 403:
                raise LLMUnavailable(
                    f"大模型鉴权失败（HTTP {resp.status_code}）：Key 无效或无权限"
                )
            if resp.status_code >= 400:
                raise LLMError(
                    f"大模型返回 HTTP {resp.status_code}：{resp.text[:300]}"
                )

            try:
                data = resp.json()
            except ValueError as exc:
                raise LLMError(f"大模型响应不是合法 JSON：{resp.text[:300]}") from exc

            try:
                content = data["choices"][0]["message"]["content"]
            except (KeyError, IndexError, TypeError) as exc:
                raise LLMError(f"大模型响应结构异常：{str(data)[:300]}") from exc

            # 「思考型」模型的预算陷阱：推理 token 也算在 max_tokens 里。
            # 给 max_tokens=8 要它答 YES/NO 时，8 个 token 全被推理吃掉，
            # content 返回空串 —— 上层只会看到"模型没说话"，评估器因此恒为
            # 「未经验证」（2026-10-26 实测：default 模型 deepseek-flash 就是这种）。
            # 这里把预算抬高一档重试一次；不改调用方的语义（它仍只要短答案）。
            usage = data.get("usage") or {}
            reasoning = ((usage.get("completion_tokens_details") or {})
                         .get("reasoning_tokens") or 0)
            finish = str(((data.get("choices") or [{}])[0]).get("finish_reason") or "")
            if (not (content or "").strip() and reasoning > 0
                    and finish == "length" and not budget_bumped
                    and attempt < retries):
                budget_bumped = True
                new_budget = max(max_tokens * 8, 512)
                logger.info(
                    f"模型把 {max_tokens} 个 token 全用于推理（reasoning={reasoning}），"
                    f"抬高预算到 {new_budget} 重试一次"
                )
                payload["max_tokens"] = new_budget
                continue

            return {
                "content": content or "",
                "model": data.get("model", cfg["model"]),
                "usage": data.get("usage", {}),
                "raw": data,
            }

        raise LLMError(f"大模型请求重试耗尽：{last_error}")

    # ── 对外接口 ──

    async def chat(
        self,
        messages: list[dict[str, Any]],
        *,
        provider: Optional[ModelProvider | str] = None,
        model: Optional[str] = None,
        temperature: float = 0.7,
        max_tokens: int = 1024,
        **_: Any,
    ) -> dict[str, Any]:
        """普通对话，返回 ``{"content": str, ...}``。"""
        return await self._post(
            messages=messages,
            provider=provider,
            model=model,
            temperature=temperature,
            max_tokens=max_tokens,
            json_mode=False,
        )

    async def chat_json(
        self,
        messages: list[dict[str, Any]],
        json_schema: Optional[dict[str, Any]] = None,
        *,
        provider: Optional[ModelProvider | str] = None,
        model: Optional[str] = None,
        temperature: float = 0.2,
        max_tokens: int = 2048,
        **_: Any,
    ) -> Any:
        """要求模型按 ``json_schema`` 输出，返回**已解析**的对象。

        ``json_schema`` 只用于提示（多数兼容网关不校验），因此这里把它写进
        追加的 system 消息，随后自行解析并对失败给出可读错误。
        """
        msgs = list(messages)
        if json_schema is not None:
            msgs.append(
                {
                    "role": "system",
                    "content": (
                        "只输出 JSON，不要任何解释文字、不要 Markdown 围栏。"
                        "必须严格符合以下 JSON Schema：\n"
                        + json.dumps(json_schema, ensure_ascii=False)
                    ),
                }
            )
        raw = await self._post(
            messages=msgs,
            provider=provider,
            model=model,
            temperature=temperature,
            max_tokens=max_tokens,
            json_mode=True,
        )
        text = _strip_fence(str(raw["content"]))
        try:
            return json.loads(text)
        except json.JSONDecodeError as exc:
            head = text[:200].replace("\n", " ")
            truncated = text[:1] in "{[" and not text.rstrip().endswith(("}", "]"))
            hint = "（输出疑似被 max_tokens 截断，可调大 max_tokens）" if truncated else ""
            raise LLMError(f"模型输出无法解析为 JSON{hint}：{head}") from exc


#: 全局单例（测试会 monkeypatch 它的 chat / chat_json）
llm_client = LLMClient()
