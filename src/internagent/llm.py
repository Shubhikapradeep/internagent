"""Provider adapter: schema-constrained calls, validation retry, free-tier throttling, fallback chain.

Providers: `groq` (free tier, OpenAI-compatible), `ollama` (local), `anthropic`, `openai`, `none`.
`llm.provider` is tried first; `llm.fallback` lists what to try when it is unreachable, rejects the key,
or is out of quota. When nothing is usable, callers fall back to rules-only extraction (heuristic.py).

Groq and Ollama cost nothing, so the USD monthly cap applies only to anthropic/openai. Groq is instead
held under its free-tier token limits (per minute and per day), measured from the `runs` table.
"""
from __future__ import annotations

import copy
import json
import logging
import os
import random
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional, Type, TypeVar

import httpx
from pydantic import BaseModel, ValidationError

from .db import DB

T = TypeVar("T", bound=BaseModel)
log = logging.getLogger(__name__)

FREE_PROVIDERS = {"groq", "ollama", "none"}
CHARS_PER_TOKEN = 3.0          # deliberately pessimistic: English averages ~4, JSON and code are lower


class BudgetExceeded(RuntimeError):
    """A spending or token budget we set ourselves is used up. Callers stop cleanly; unfinished work carries over."""


class DailyTokenBudget(BudgetExceeded):
    pass


class LLMUnavailable(RuntimeError):
    """This backend cannot be used right now (not configured, unreachable, bad key, or out of quota)."""


def strictify(schema: dict[str, Any]) -> dict[str, Any]:
    """Make a Pydantic JSON schema acceptable to strict structured outputs.

    Strict mode needs every object to list all its properties as required and forbid extras, and it
    rejects `default`. Optional fields stay optional by being nullable (Pydantic already emits anyOf null).
    """
    out = copy.deepcopy(schema)

    def walk(node: Any, is_property_map: bool = False) -> None:
        if isinstance(node, dict):
            if not is_property_map:        # a property *named* "title" or "default" must survive
                node.pop("default", None)
                node.pop("title", None)
                if node.get("type") == "object" and "properties" in node:
                    node["required"] = list(node["properties"])
                    node["additionalProperties"] = False
            for key, v in node.items():
                walk(v, is_property_map=(key == "properties" and not is_property_map))
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(out)
    return out


class LLM:
    def __init__(self, settings: dict[str, Any], db: DB,
                 fake: Optional[Callable[[str, str, str, Type[BaseModel]], dict]] = None,
                 http_client: Optional[httpx.Client] = None, groq_client: Any = None,
                 clock: Optional[Callable[[], datetime]] = None, sleep: Optional[Callable[[float], None]] = None):
        self.cfg = settings["llm"]
        self.db = db
        self.fake = fake                       # tests: fn(model, system, user, schema) -> dict
        self._api_client = None                # anthropic / openai SDK client
        self._groq = groq_client               # tests inject an openai.OpenAI built on a mock transport
        self._http = http_client               # ollama HTTP client (tests inject a MockTransport one)
        self._now = clock or (lambda: datetime.now(timezone.utc))
        self._sleep = sleep or time.sleep
        self.on_wait: Callable[[str], None] = lambda msg: log.warning(msg)
        self._down: dict[str, str] = {}
        self._ready: set[str] = set()
        self._groq_strict_ok = True
        self.last_label = ""                   # "groq:openai/gpt-oss-120b" for the most recent successful call

    # ----- configuration -----

    @property
    def provider(self) -> str:
        return self.cfg.get("provider", "anthropic")

    @property
    def chain(self) -> list[str]:
        if self.provider == "none":
            return []
        out = [self.provider]
        out += [b for b in self.cfg.get("fallback", []) if b not in out and b != "none"]
        return out

    @property
    def small(self) -> str:
        return self.cfg["model_small"]

    @property
    def mid(self) -> str:
        return self.cfg["model_mid"]

    @property
    def max_jd_chars(self) -> int:
        return int(self.cfg.get("max_jd_chars", 10000))

    def _sub(self, name: str) -> dict[str, Any]:
        return self.cfg.get(name, {}) or {}

    def _model_for(self, backend: str, requested: str) -> str:
        if backend == self.provider:
            return requested
        try:
            return self._sub("fallback_models")[backend]
        except KeyError:
            raise LLMUnavailable(f"no model configured for fallback '{backend}' (llm.fallback_models)") from None

    @property
    def unavailable_reason(self) -> str:
        if not self.chain:
            return "llm.provider is 'none'"
        return "; ".join(f"{b}: {self._down.get(b, 'ok')}" for b in self.chain)

    # ----- availability -----

    def usable(self) -> bool:
        """True if at least one backend in the chain can be called. Cheap and cached."""
        if self.fake:
            return True
        return any(self._backend_ready(b) for b in self.chain)

    def mark_unavailable(self, reason: str) -> None:
        for b in self.chain:
            self._down.setdefault(b, reason)

    def _set_down(self, backend: str, reason: str) -> None:
        if backend not in self._down:
            log.warning("LLM backend '%s' unavailable: %s", backend, reason)
        self._down[backend] = reason

    def _backend_ready(self, backend: str) -> bool:
        if backend in self._down:
            return False
        if backend in self._ready:
            return True
        ok = {"groq": self._groq_ready, "ollama": self._ollama_ready}.get(backend, self._api_ready)(backend)
        if ok:
            self._ready.add(backend)
        return ok

    def _api_ready(self, backend: str) -> bool:
        env = self.cfg.get("api_key_env", "ANTHROPIC_API_KEY")
        if not os.environ.get(env):
            self._set_down(backend, f"{env} not set")
            return False
        return True

    def _groq_ready(self, backend: str) -> bool:
        if self._groq is not None:
            return True
        env = self._sub("groq").get("api_key_env", "GROQ_API_KEY")
        if not os.environ.get(env):
            self._set_down(backend, f"{env} not set (put it in ~/.internagent/env)")
            return False
        try:
            import openai  # noqa: F401
        except ImportError:
            self._set_down(backend, "openai package missing (pip install -e '.[openai]')")
            return False
        return True

    def _ollama_url(self) -> str:
        return self._sub("ollama").get("base_url", "http://localhost:11434").rstrip("/")

    def _http_client(self) -> httpx.Client:
        if self._http is None:
            self._http = httpx.Client(timeout=float(self._sub("ollama").get("request_timeout_s", 300)))
        return self._http

    def _ollama_ready(self, backend: str) -> bool:
        try:
            resp = self._http_client().get(f"{self._ollama_url()}/api/tags", timeout=5)
            resp.raise_for_status()
        except (httpx.HTTPError, OSError) as e:
            self._set_down(backend, f"not reachable at {self._ollama_url()} ({type(e).__name__})")
            return False
        installed = {m.get("name", "") for m in resp.json().get("models", [])}
        installed |= {n.removesuffix(":latest") for n in installed}
        wanted = {self._model_for("ollama", self.small), self._model_for("ollama", self.mid)}
        missing = wanted - installed
        if missing:
            self._set_down(backend, f"model(s) not pulled: {', '.join(sorted(missing))} (run: ollama pull <model>)")
            return False
        return True

    # ----- cost and budgets -----

    def _cost(self, backend: str, model: str, tin: int, tout: int) -> float:
        if backend in FREE_PROVIDERS:
            return 0.0
        p = self.cfg.get("price_per_mtok", {}).get(model, {"in": 0, "out": 0})
        return tin / 1e6 * p["in"] + tout / 1e6 * p["out"]

    def _check_budget(self, backend: str) -> None:
        if backend in FREE_PROVIDERS:
            return
        cap = float(self.cfg.get("monthly_cap_usd", 15))
        if self.db.month_cost() >= cap:
            raise BudgetExceeded(f"Monthly LLM cap ${cap:.2f} reached; raise llm.monthly_cap_usd to continue.")

    def _wait(self, seconds: float, why: str) -> None:
        self.on_wait(f"{why}: waiting {seconds:.0f}s")
        self._sleep(max(0.0, seconds))

    def _tokens_since(self, model: str, since: datetime) -> list[tuple[datetime, int]]:
        rows = self.db.q("SELECT started, tokens_in + tokens_out AS t FROM runs WHERE model=? AND started>=? ORDER BY started",
                         [model, since.isoformat(timespec="seconds")])
        return [(datetime.fromisoformat(r["started"]), int(r["t"])) for r in rows if r["t"]]

    def _reserve_groq(self, model: str, estimate: int) -> None:
        """Stay under free-tier limits, using token counts recorded in the runs table."""
        g = self._sub("groq")
        margin = float(g.get("safety_margin", 0.9))
        per_day = int(g.get("tokens_per_day", 200_000)) * margin
        per_minute = int(g.get("tokens_per_minute", 8_000)) * margin
        used_day = sum(t for _, t in self._tokens_since(model, self._now() - timedelta(hours=24)))
        if used_day + estimate > per_day:
            raise DailyTokenBudget(f"Groq daily token budget reached ({used_day:,} used of {int(per_day):,} allowed in 24h); "
                                   "remaining jobs carry over to the next run.")
        if estimate > per_minute:
            log.warning("one request (~%d tokens) is larger than the per-minute budget (%d); lower llm.max_jd_chars", estimate, per_minute)
        while True:
            now = self._now()
            recent = self._tokens_since(model, now - timedelta(seconds=60))
            used = sum(t for _, t in recent)
            if not recent or used + estimate <= per_minute:
                return
            drop, remaining = 0, used
            for stamp, t in recent:                # find when enough old usage leaves the 60s window
                remaining -= t
                drop = max(0.0, (stamp + timedelta(seconds=60) - now).total_seconds()) + 1
                if remaining + estimate <= per_minute:
                    break
            self._wait(drop, f"Groq per-minute limit ({used:,}/{int(per_minute):,} tokens used)")

    # ----- backends -----

    def _groq_client(self) -> Any:
        if self._groq is None:
            import openai
            g = self._sub("groq")
            self._groq = openai.OpenAI(base_url=g.get("base_url", "https://api.groq.com/openai/v1"),
                                       api_key=os.environ[g.get("api_key_env", "GROQ_API_KEY")],
                                       max_retries=0, timeout=float(g.get("request_timeout_s", 120)))
        return self._groq

    @staticmethod
    def _retry_after(err: Any) -> Optional[float]:
        try:
            return float(err.response.headers.get("retry-after"))
        except (AttributeError, TypeError, ValueError):
            return None

    def _call_groq(self, model: str, system: str, user: str, schema: Type[BaseModel]) -> tuple[Any, int, int]:
        import openai
        g = self._sub("groq")
        max_out = int(g.get("max_output_tokens", 1500))
        js = schema.model_json_schema()
        estimate = int((len(system) + len(user) + len(json.dumps(js))) / CHARS_PER_TOKEN) + max_out
        self._reserve_groq(model, estimate)
        client = self._groq_client()
        retries, max_wait = int(g.get("max_retries", 4)), float(g.get("max_retry_wait_s", 90))
        strict = model in g.get("strict_models", []) and self._groq_strict_ok
        attempt = 0
        while True:
            fmt = {"type": "json_schema", "json_schema": {"name": schema.__name__, "strict": strict,
                                                          "schema": strictify(js) if strict else js}}
            kwargs: dict[str, Any] = dict(model=model, temperature=0, max_completion_tokens=max_out, response_format=fmt,
                                          messages=[{"role": "system", "content": system}, {"role": "user", "content": user}])
            if "gpt-oss" in model and g.get("reasoning_effort"):
                kwargs["extra_body"] = {"reasoning_effort": g["reasoning_effort"]}
            try:
                resp = client.chat.completions.create(**kwargs)
                return resp.choices[0].message.content, resp.usage.prompt_tokens, resp.usage.completion_tokens
            except openai.RateLimitError as e:
                wait = self._retry_after(e)
                if wait is None:
                    wait = min(5 * 2 ** attempt, 60)
                if wait > max_wait or attempt >= retries:
                    self._set_down("groq", f"rate limited (retry-after {wait:.0f}s); likely out of free quota")
                    raise LLMUnavailable(self._down["groq"]) from e
                attempt += 1
                self._wait(wait + random.uniform(0, 1.5), "Groq 429")
            except openai.AuthenticationError as e:
                self._set_down("groq", "AUTH_REQUIRED: Groq rejected the API key")
                raise LLMUnavailable(self._down["groq"]) from e
            except (openai.APIConnectionError, openai.APITimeoutError) as e:
                self._set_down("groq", f"not reachable ({type(e).__name__})")
                raise LLMUnavailable(self._down["groq"]) from e
            except openai.BadRequestError as e:
                if strict:                                    # this model/schema combination rejects strict mode
                    log.warning("Groq rejected strict schema for %s; retrying with strict=false", model)
                    self._groq_strict_ok, strict = False, False
                    continue
                raise RuntimeError(f"Groq rejected the request: {str(e)[:300]}") from e
            except openai.APIStatusError as e:
                if e.status_code >= 500 and attempt < retries:
                    attempt += 1
                    self._wait(min(5 * 2 ** attempt, 60), f"Groq HTTP {e.status_code}")
                    continue
                self._set_down("groq", f"HTTP {e.status_code}")
                raise LLMUnavailable(self._down["groq"]) from e

    def _call_ollama(self, model: str, system: str, user: str, schema: Type[BaseModel]) -> tuple[Any, int, int]:
        """Ollama native /api/chat with `format` = the Pydantic JSON schema (structured outputs)."""
        o = self._sub("ollama")
        payload: dict[str, Any] = {
            "model": model, "stream": False, "format": schema.model_json_schema(),
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            # Ollama's default context is small and silently truncates long JDs, so set it explicitly.
            "options": {"temperature": 0, "seed": 0, "num_ctx": int(o.get("num_ctx", 8192))},
        }
        if "qwen3" in model:
            payload["think"] = False
        try:
            resp = self._http_client().post(f"{self._ollama_url()}/api/chat", json=payload)
            resp.raise_for_status()
        except (httpx.ConnectError, httpx.TimeoutException) as e:
            self._set_down("ollama", f"not reachable at {self._ollama_url()} ({type(e).__name__})")
            raise LLMUnavailable(self._down["ollama"]) from e
        except httpx.HTTPStatusError as e:
            raise RuntimeError(f"Ollama error {e.response.status_code}: {e.response.text[:300]}") from e
        body = resp.json()
        return (body.get("message") or {}).get("content", ""), int(body.get("prompt_eval_count", 0)), int(body.get("eval_count", 0))

    def _call_api(self, backend: str, model: str, system: str, user: str, schema: Type[BaseModel]) -> tuple[Any, int, int]:
        if self._api_client is None:
            key = os.environ.get(self.cfg.get("api_key_env", "ANTHROPIC_API_KEY"))
            if backend == "anthropic":
                import anthropic
                self._api_client = anthropic.Anthropic(api_key=key)
            else:
                import openai
                self._api_client = openai.OpenAI(api_key=key)
        js = schema.model_json_schema()
        if backend == "anthropic":
            tool = {"name": "submit", "description": f"Submit the {schema.__name__} result.", "input_schema": js}
            resp = self._api_client.messages.create(model=model, max_tokens=4096, system=system,
                                                    messages=[{"role": "user", "content": user}],
                                                    tools=[tool], tool_choice={"type": "tool", "name": "submit"})
            block = next(b for b in resp.content if getattr(b, "type", "") == "tool_use")
            return block.input, resp.usage.input_tokens, resp.usage.output_tokens
        resp = self._api_client.chat.completions.create(
            model=model, messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
            response_format={"type": "json_schema", "json_schema": {"name": schema.__name__, "schema": js}})
        return resp.choices[0].message.content, resp.usage.prompt_tokens, resp.usage.completion_tokens

    def _call(self, model: str, system: str, user: str, schema: Type[BaseModel]) -> tuple[Any, int, int, str, str]:
        """Try each backend in the chain. Returns (data, tokens_in, tokens_out, backend, model_used)."""
        if self.fake:
            self._check_budget(self.provider)
            return self.fake(model, system, user, schema), 0, 0, "fake", model
        for backend in self.chain:
            if not self._backend_ready(backend):
                continue
            used_model = self._model_for(backend, model)
            self._check_budget(backend)
            try:
                if backend == "groq":
                    data, tin, tout = self._call_groq(used_model, system, user, schema)
                elif backend == "ollama":
                    data, tin, tout = self._call_ollama(used_model, system, user, schema)
                else:
                    data, tin, tout = self._call_api(backend, used_model, system, user, schema)
                return data, tin, tout, backend, used_model
            except LLMUnavailable as e:
                log.warning("falling back from %s: %s", backend, e)
        raise LLMUnavailable(self.unavailable_reason)

    def structured(self, stage: str, model: str, system: str, user: str, schema: Type[T]) -> T:
        err = ""
        for _attempt in range(2):
            prompt = user if not err else f"{user}\n\nYour previous output failed validation:\n{err}\nReturn a corrected result."
            try:
                data, tin, tout, backend, used_model = self._call(model, system, prompt, schema)
            except LLMUnavailable as e:
                self.db.log_run(stage, False, f"unavailable: {e}", model)
                raise
            except BudgetExceeded:
                raise
            except Exception as e:  # network / API error
                self.db.log_run(stage, False, repr(e), model)
                raise
            cost = self._cost(backend, used_model, tin, tout)
            try:
                if isinstance(data, str):          # groq and ollama return the JSON as text
                    data = json.loads(data)
                obj = schema.model_validate(data)
                self.db.log_run(stage, True, "", used_model, tin, tout, cost)
                self.last_label = f"{backend}:{used_model}"
                return obj
            except (ValidationError, json.JSONDecodeError) as e:
                err = str(e)[:2000]
                self.db.log_run(stage, False, f"validation: {err[:300]}", used_model, tin, tout, cost)
        raise ValueError(f"{stage}: output failed validation twice")
