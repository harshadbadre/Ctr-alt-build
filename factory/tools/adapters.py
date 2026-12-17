#!/usr/bin/env python3
"""
Execution adapters for Ctrl+Alt+Build (stdlib only).

An adapter runs ONE agent: it gets the agent's operating procedure (its skill) as the system prompt,
a brief as the user message, and a sandboxed set of tools, and loops until the model returns a final
answer (the AGENT REPORT). The workflow logic never depends on a specific CLI or provider - it only
calls `Adapter.run_agent(...)`.

Implemented here: `OpenAICompatAdapter` - any OpenAI-compatible `/chat/completions` endpoint with
tool calling (free tiers, open-weight models served locally or by a provider).
Not implemented: a Claude Code adapter for headless runs and an OpenCode CLI adapter (the interface
below is what they would implement). The `/factory` skill still drives Claude Code subagents by hand.

Rules enforced here, not just requested in prompts:
  * the API key comes from the environment (FACTORY_LLM_API_KEY) and is never written to disk or
    given to an agent's shell; transcripts are scrubbed of it,
  * in buildathon mode a Claude-family model (or provider URL) is refused before any call,
  * token usage is exactly what the API returned; if the API returns none it is recorded as null,
    never estimated,
  * agents can only write where their skill allows (same scopes as the guard hook),
  * every agent shell command runs under the factory's own git identity.
"""
from __future__ import annotations

import fnmatch
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_FORBIDDEN = ("claude", "opus", "sonnet", "haiku", "fable", "anthropic")
SECRET_ENV = ("FACTORY_LLM_API_KEY", "FACTORY_TOKEN", "SUNSET_NPM_TOKEN", "GITHUB_TOKEN", "GH_TOKEN", "NPM_TOKEN")
MAX_OUT = 8000
LEAK_RE = re.compile(r"\b(llm_[A-Za-z0-9]{16,}|sk-[A-Za-z0-9_-]{16,}|gsk_[A-Za-z0-9]{20,}|AQ\.[A-Za-z0-9_-]{30,}|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}|ft_[A-Za-z0-9]{24,}|ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})")
# The shared model has a 131,072-token window. The API's own prompt_tokens figure triggers compaction; a
# character count is only a safety net for backends that report no usage (it is never reported as usage).
CONTEXT_TOKENS = int(os.environ.get("FACTORY_LLM_CONTEXT_TOKENS") or 131072)
COMPACT_AT = 0.72
COMPACT_CHARS = 330_000
FAILOVER_RETRIES = 2  # with a fallback model configured, give up on a struggling primary after a couple of quick tries


def total_chars(messages: list) -> int:
    return sum(len(m.get("content") or "") + len(json.dumps(m.get("tool_calls") or "")) for m in messages)


def compact(messages: list, keep_last: int = 10, stub: int = 240) -> int:
    """Shrink old tool results and old file contents in tool-call arguments, keeping the system prompt, the brief,
    the latest turns and every message (so tool_call/result pairs stay valid). Returns how many were shortened."""
    n = 0
    for m in messages[2:-keep_last]:
        c = m.get("content")
        if m.get("role") == "tool" and c and len(c) > stub:
            m["content"] = c[:stub] + "\n...[older output elided to save context]"
            n += 1
        for call in m.get("tool_calls") or []:
            fn = call.get("function") or {}
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except ValueError:
                continue
            if isinstance(args, dict) and any(isinstance(v, str) and len(v) > stub for v in args.values()):
                fn["arguments"] = json.dumps({k: (v[:stub] + " ...[elided]" if isinstance(v, str) and len(v) > stub else v)
                                              for k, v in args.items()})
                n += 1
    return n


class AdapterError(Exception):
    """Configuration or transport failure of an adapter (never a model's mistake)."""


def check_allowed(model: str, base_url: str, mode: str, patterns=DEFAULT_FORBIDDEN) -> None:
    if mode != "buildathon":
        return
    for p in patterns:
        if p in (model or "").lower() or p in (base_url or "").lower():
            raise AdapterError(f"configuration error: '{model}' at {base_url} is not allowed in buildathon mode "
                               f"(free or open-weight models only; '{p}' is forbidden)")


# --------------------------------------------------------------------------- #
# Tools exposed to the model
# --------------------------------------------------------------------------- #
def _tool(name, desc, props, req):
    return {"type": "function", "function": {"name": name, "description": desc,
                                             "parameters": {"type": "object", "properties": props, "required": req}}}


S = {"type": "string"}
I = {"type": "integer"}
TOOL_DEFS = {
    "read_file": _tool("read_file", "Read a text file. Relative paths are relative to your working directory.",
                       {"path": S, "offset": I, "limit": I}, ["path"]),
    "list_files": _tool("list_files", "List files matching a glob pattern (e.g. '**/*.ts') under a directory.",
                        {"pattern": S, "path": S}, ["pattern"]),
    "search": _tool("search", "Search file contents with a regular expression; returns file:line:text.",
                    {"pattern": S, "path": S, "glob": S}, ["pattern"]),
    "write_file": _tool("write_file", "Create or overwrite a file with the given content.",
                        {"path": S, "content": S}, ["path", "content"]),
    "edit_file": _tool("edit_file", "Replace one exact occurrence of old_string with new_string in a file.",
                       {"path": S, "old_string": S, "new_string": S}, ["path", "old_string", "new_string"]),
    "run_command": _tool("run_command", "Run a shell command in your working directory and return its output "
                         "and exit code.", {"command": S, "timeout_seconds": I}, ["command"]),
}
CLAUDE_TOOL_MAP = {"Read": ["read_file"], "Glob": ["list_files"], "Grep": ["search"], "Write": ["write_file"],
                   "Edit": ["edit_file"], "Bash": ["run_command"]}


def tools_for(agent_tools: list[str]) -> list[str]:
    names = []
    for t in agent_tools:
        for n in CLAUDE_TOOL_MAP.get(t.strip(), []):
            if n not in names:
                names.append(n)
    return names


class Sandbox:
    """Executes tool calls. `write_check(path) -> str|None` returns a refusal reason; `shell_check(cmd)` likewise."""

    def __init__(self, workdir: Path, read_roots, write_check, shell_check, env_extra=None, secrets=()):
        self.workdir = Path(workdir).resolve()
        self.read_roots = [Path(r).resolve() for r in read_roots] + [self.workdir]
        self.write_check, self.shell_check = write_check, shell_check
        self.env_extra, self.secrets = env_extra or {}, [s for s in secrets if s]

    def _path(self, p: str) -> Path:
        q = Path(p)
        return (q if q.is_absolute() else self.workdir / q).resolve()

    def _readable(self, p: Path) -> bool:
        return any(p == r or r in p.parents for r in self.read_roots)

    def scrub(self, text: str) -> str:
        for s in self.secrets:
            text = text.replace(s, "***")
        return LEAK_RE.sub("***", text)  # also catches a token that was merely echoed or typed by the model

    def call(self, name: str, args: dict) -> str:
        try:
            return self.scrub(getattr(self, "t_" + name)(**args))
        except TypeError as e:
            return f"ERROR: bad arguments for {name}: {e}"
        except Exception as e:  # tool failures are reported to the model, never crash the run
            return f"ERROR: {type(e).__name__}: {e}"

    def t_read_file(self, path, offset=0, limit=400):
        p = self._path(path)
        if not self._readable(p):
            return f"ERROR: {path} is outside the folders you may read"
        if not p.is_file():
            return f"ERROR: {path} does not exist"
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
        offset, limit = max(int(offset or 0), 0), max(1, min(int(limit or 400), 2000))
        body = "\n".join(f"{i + 1}\t{l}" for i, l in enumerate(lines[offset:offset + limit], offset))
        return body[:MAX_OUT * 3] + (f"\n... ({len(lines)} lines total)" if len(lines) > offset + limit else "")

    def t_list_files(self, pattern, path="."):
        base = self._path(path)
        if not self._readable(base):
            return f"ERROR: {path} is outside the folders you may read"
        skip = {".git", "node_modules", "__pycache__", ".venv"}
        # pathlib's glob: '**/*.py' matches top-level files too (fnmatch does not), like a shell's globstar
        if Path(pattern).is_absolute() or pattern.startswith(".."):
            return "ERROR: give a relative pattern such as '**/*.py' and put the folder in the `path` argument"
        out = [p.relative_to(base).as_posix() for p in base.glob(pattern)
               if p.is_file() and not (skip & set(p.relative_to(base).parts))]
        return "\n".join(sorted(out)[:300]) or "(no matches)"

    def t_search(self, pattern, path=".", glob="*"):
        base = self._path(path)
        if not self._readable(base):
            return f"ERROR: {path} is outside the folders you may read"
        rx, out = re.compile(pattern), []
        files = [base] if base.is_file() else [p for p in base.rglob("*") if p.is_file()]
        for f in files:
            parts = set(f.parts)
            if parts & {".git", "node_modules", "__pycache__"} or not fnmatch.fnmatch(f.name, glob):
                continue
            try:
                for n, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1):
                    if rx.search(line):
                        out.append(f"{f.relative_to(self.workdir) if self.workdir in f.parents else f}:{n}:{line.strip()[:200]}")
            except (UnicodeDecodeError, OSError):
                continue
            if len(out) >= 200:
                break
        return "\n".join(out) or "(no matches)"

    def t_write_file(self, path, content):
        p = self._path(path)
        why = self.write_check(p)
        if why:
            return f"REFUSED: {why}"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        return f"wrote {len(content)} characters to {path}"

    def t_edit_file(self, path, old_string, new_string):
        p = self._path(path)
        why = self.write_check(p)
        if why:
            return f"REFUSED: {why}"
        if not p.is_file():
            return f"ERROR: {path} does not exist"
        text = p.read_text(encoding="utf-8")
        if text.count(old_string) != 1:
            return f"ERROR: old_string must occur exactly once (found {text.count(old_string)})"
        p.write_text(text.replace(old_string, new_string), encoding="utf-8")
        return f"edited {path}"

    def t_run_command(self, command, timeout_seconds=300):
        """Run a shell command. Its output goes to a temporary FILE, not a pipe: a server (or any process) the command leaves running in the
        background keeps a pipe open for as long as it lives, which made the old pipe-based call wait for it - forever, since servers do not
        exit. With a file the call returns as soon as the shell itself exits, and the background process keeps running. On a timeout the
        command's whole process tree is killed."""
        why = self.shell_check(command)
        if why:
            return f"REFUSED: {why}"
        env = {k: v for k, v in os.environ.items() if k not in SECRET_ENV}
        env.update(self.env_extra)
        shell = shutil.which("bash")
        argv = [shell, "-c", command] if shell else command
        limit = max(1, min(int(timeout_seconds or 300), 1800))
        timed_out = False
        with tempfile.TemporaryFile() as sink:
            kw = {"start_new_session": True} if os.name != "nt" else {}
            proc = subprocess.Popen(argv, shell=not shell, cwd=self.workdir, stdin=subprocess.DEVNULL, stdout=sink,
                                    stderr=subprocess.STDOUT, env=env, **kw)
            try:
                code = proc.wait(timeout=limit)
            except subprocess.TimeoutExpired:
                timed_out, code = True, 124
                self._kill_tree(proc)
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    pass
            sink.seek(0)
            out = sink.read().decode("utf-8", "replace")
        if timed_out:
            out += f"\nTIMEOUT after {limit}s (the command was stopped)"
        out = out if len(out) <= MAX_OUT else out[:MAX_OUT // 2] + "\n...[truncated]...\n" + out[-MAX_OUT // 2:]
        return f"exit code {code}\n{out}"

    @staticmethod
    def _kill_tree(proc) -> None:
        try:
            if os.name == "nt":
                subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True, timeout=20)
            else:
                import signal
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except (OSError, subprocess.SubprocessError):
            proc.kill()


# --------------------------------------------------------------------------- #
# OpenAI-compatible adapter
# --------------------------------------------------------------------------- #
class OpenAICompatAdapter:
    name = "openai-compatible"

    def __init__(self, base_url=None, api_key=None, mode="buildathon", timeout=None, retries=None, sleep=time.sleep,
                 forbidden=DEFAULT_FORBIDDEN, fallback=None, clock=time.time):
        self.base_url = (base_url or os.environ.get("FACTORY_LLM_BASE_URL") or "").rstrip("/")
        self._key = api_key or os.environ.get("FACTORY_LLM_API_KEY") or self._key_from_file()
        # a shared model serves ~12-15 tokens/s: a long answer legitimately takes minutes, and a retried
        # request only adds load for everyone, so the default is generous
        timeout = timeout or float(os.environ.get("FACTORY_LLM_TIMEOUT") or 900)
        # FACTORY_LLM_RETRIES: how many times one model call is retried (waits grow to 60 s). More patience on a flaky connection keeps an
        # agent's conversation alive instead of failing it and starting a new agent from scratch.
        retries = retries or int(os.environ.get("FACTORY_LLM_RETRIES") or 6)
        self.mode, self.timeout, self.retries, self.sleep, self.forbidden = mode, timeout, retries, sleep, forbidden
        if not self.base_url:
            raise AdapterError("configuration error: set FACTORY_LLM_BASE_URL (an OpenAI-compatible URL, "
                               "e.g. https://host/v1)")
        self.clock, self.on_event, self.fb_until = clock, None, 0.0
        self.fallback = fallback if fallback is not None else self._fallback_from_env()

    @staticmethod
    def _fallback_from_env():
        """A second provider used automatically while the first one is out of quota or down:
        FACTORY_LLM_FALLBACK_BASE_URL / _MODEL / _API_KEY (or _API_KEY_FILE) / _EXTRA_JSON / _CONTEXT_TOKENS / _COOLDOWN."""
        url = (os.environ.get("FACTORY_LLM_FALLBACK_BASE_URL") or "").rstrip("/")
        if not url:
            return None
        model = os.environ.get("FACTORY_LLM_FALLBACK_MODEL") or ""
        if not model:
            raise AdapterError("configuration error: FACTORY_LLM_FALLBACK_MODEL is required with FACTORY_LLM_FALLBACK_BASE_URL")
        key = os.environ.get("FACTORY_LLM_FALLBACK_API_KEY") or ""
        kf = os.environ.get("FACTORY_LLM_FALLBACK_API_KEY_FILE")
        if not key and kf:
            try:
                key = Path(kf).expanduser().read_text(encoding="utf-8").strip()
            except OSError as e:
                raise AdapterError(f"configuration error: cannot read FACTORY_LLM_FALLBACK_API_KEY_FILE: {e.strerror}")
        extra = {}
        if os.environ.get("FACTORY_LLM_FALLBACK_EXTRA_JSON"):
            try:
                extra = json.loads(os.environ["FACTORY_LLM_FALLBACK_EXTRA_JSON"])
            except ValueError:
                raise AdapterError("configuration error: FACTORY_LLM_FALLBACK_EXTRA_JSON is not valid JSON")
        return {"base_url": url, "key": key, "model": model, "extra": extra,
                "context": int(os.environ.get("FACTORY_LLM_FALLBACK_CONTEXT_TOKENS") or CONTEXT_TOKENS),
                "cooldown": float(os.environ.get("FACTORY_LLM_FALLBACK_COOLDOWN") or 300)}

    def on_fallback(self) -> bool:
        return bool(self.fallback) and self.clock() < self.fb_until

    def context_limit(self) -> int:
        return self.fallback["context"] if self.on_fallback() else CONTEXT_TOKENS

    def _event(self, msg: str) -> None:
        if self.on_event:
            try:
                self.on_event(msg)
            except Exception:
                pass

    @staticmethod
    def _key_from_file() -> str:
        """FACTORY_LLM_API_KEY_FILE: a file OUTSIDE the repository that holds only the key (so the key is never
        typed into a shell history or a project file)."""
        path = os.environ.get("FACTORY_LLM_API_KEY_FILE")
        if not path:
            return ""
        try:
            return Path(path).expanduser().read_text(encoding="utf-8").strip()
        except OSError as e:
            raise AdapterError(f"configuration error: cannot read FACTORY_LLM_API_KEY_FILE: {e.strerror}")

    def validate(self, model: str) -> None:
        if not model:
            raise AdapterError("configuration error: no model name (set FACTORY_LLM_MODEL)")
        check_allowed(model, self.base_url, self.mode, self.forbidden)
        if self.fallback:  # the fallback model is held to the same model policy as the primary
            check_allowed(self.fallback["model"], self.fallback["base_url"], self.mode, self.forbidden)

    def _post(self, body: dict) -> dict:
        """One model call. With a fallback configured, a primary that keeps failing (rate limit / overload / outage) is
        abandoned after a couple of quick tries and the fallback serves calls for a cooldown, then the primary is tried again."""
        fb = self.fallback
        if fb and self.clock() < self.fb_until:
            return self._send(fb, self._fb_body(body), self.retries)
        try:
            return self._send({"base_url": self.base_url, "key": self._key}, body, FAILOVER_RETRIES if fb else self.retries)
        except AdapterError as e:
            if not fb or not str(e).startswith("model call failed after"):
                raise  # a bad key, a wrong URL or a 400 is a configuration problem: never hide it behind a fallback
            spent = bool(re.search(r"HTTP (402|403)", str(e)))  # an exhausted budget does not come back within minutes
            cooldown = max(fb["cooldown"], 3600) if spent else fb["cooldown"]
            self.fb_until = self.clock() + cooldown
            self._event(f"primary model unavailable ({str(e)[:100].strip()}); using the fallback model {fb['model']} "
                        f"for the next {cooldown:.0f}s")
            return self._send(fb, self._fb_body(body), self.retries)

    def _fb_body(self, body: dict) -> dict:
        b = dict(body)
        b["model"] = self.fallback["model"]
        b.update({k: v for k, v in self.fallback["extra"].items() if k not in ("model", "messages", "tools", "tool_choice")})
        return b

    @staticmethod
    def _for_endpoint(ep: dict, body: dict) -> dict:
        """Make the conversation acceptable to THIS provider. Gemini's thinking models require a `thought_signature` on every
        tool call in the history, and the conversation may have been started by another provider (after a failover): those
        calls get Google's documented placeholder. Other providers reject Google's extra field, so it is removed for them."""
        msgs = body.get("messages")
        if not msgs:
            return body
        google = "generativelanguage.googleapis.com" in (ep.get("base_url") or "")
        out = []
        for m in msgs:
            tcs = m.get("tool_calls") if m.get("role") == "assistant" else None
            if tcs:
                new = []
                for tc in tcs:
                    tc = dict(tc)
                    sig = ((tc.get("extra_content") or {}).get("google") or {}).get("thought_signature") \
                        if isinstance(tc.get("extra_content"), dict) else None
                    if google and not sig:
                        tc["extra_content"] = {"google": {"thought_signature": "skip_thought_signature_validator"}}
                    elif not google:
                        tc.pop("extra_content", None)
                    new.append(tc)
                m = {**m, "tool_calls": new}
            out.append(m)
        return {**body, "messages": out}

    def _send(self, ep: dict, body: dict, retries: int) -> dict:
        body = self._for_endpoint(ep, body)
        key = ep.get("key") or ""
        # some providers sit behind bot filters that reject urllib's default signature (Cloudflare error 1010)
        headers = {"Content-Type": "application/json", "User-Agent": "ctrl-alt-build-agent/1.0", "Accept": "application/json"}
        if key:
            headers["Authorization"] = f"Bearer {key}"
        data = json.dumps(body).encode("utf-8")
        last = None
        for attempt in range(retries):
            try:
                req = urllib.request.Request(f"{ep['base_url']}/chat/completions", data=data, headers=headers)
                with urllib.request.urlopen(req, timeout=self.timeout) as r:
                    return json.loads(r.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                detail = e.read().decode("utf-8", "replace")[:300].replace(key, "***") if key else ""
                e.close()
                last = f"HTTP {e.code} {detail}"
                if e.code == 402 or (e.code == 403 and re.search(r"limit|quota|credit|budget|exceeded", detail, re.I)):
                    # the key's budget is spent (e.g. a team credit cap): retrying cannot help, but a fallback model can
                    raise AdapterError(f"model call failed after {attempt + 1} attempts: {last}")
                if e.code not in (408, 409, 425, 429, 500, 502, 503, 504):
                    raise AdapterError(f"model call failed: {last}")
                wait = float(e.headers.get("Retry-After") or 0) or min(2 ** attempt * 2, 60)  # shared rate limits
            except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
                last, wait = f"{type(e).__name__}: {e}", min(2 ** attempt * 2, 60)
            self.sleep(min(wait, 60))
        raise AdapterError(f"model call failed after {retries} attempts: {last}")

    def run_agent(self, *, agent: str, model: str, system: str, brief: str, sandbox: Sandbox, tool_names: list[str],
                  max_turns: int = 40, transcript: Path | None = None, extra: dict | None = None) -> dict:
        """Returns {text, usage:[per-call records], turns, finished}. Never raises for a model's mistakes."""
        self.validate(model)
        tools = [TOOL_DEFS[n] for n in tool_names]
        messages = [{"role": "system", "content": system}, {"role": "user", "content": brief}]
        usage, text, finished = [], "", False

        def log(rec):
            if transcript:
                transcript.parent.mkdir(parents=True, exist_ok=True)
                line = sandbox.scrub(json.dumps(rec, ensure_ascii=False))
                with transcript.open("a", encoding="utf-8") as f:
                    f.write(line + "\n")

        log({"role": "system", "content": system})
        log({"role": "user", "content": brief})
        last_prompt = 0
        for turn in range(max_turns):
            t0 = time.time()
            on_fb = self.on_fallback()  # a small-window fallback (e.g. an 8k-tokens/min free tier) needs tighter compaction
            if last_prompt > self.context_limit() * COMPACT_AT or total_chars(messages) > (self.context_limit() * 3 if on_fb else COMPACT_CHARS):
                if compact(messages):
                    log({"role": "system", "content": f"[context compacted at turn {turn}]"})
            body = {"model": model, "messages": messages}
            if tools:
                body.update(tools=tools, tool_choice="auto")
            if os.environ.get("FACTORY_LLM_TEMPERATURE"):
                body["temperature"] = float(os.environ["FACTORY_LLM_TEMPERATURE"])
            if os.environ.get("FACTORY_LLM_EXTRA_JSON"):  # provider-specific knobs, e.g. {"reasoning_effort": "low"}
                try:
                    extra = json.loads(os.environ["FACTORY_LLM_EXTRA_JSON"])
                except ValueError:
                    raise AdapterError("configuration error: FACTORY_LLM_EXTRA_JSON is not valid JSON")
                body.update({k: v for k, v in extra.items() if k not in ("model", "messages", "tools", "tool_choice")})
            resp = None
            for attempt in range(3):
                try:
                    resp = self._post(body)
                    break
                except AdapterError as e:
                    msg = str(e)
                    # "request too large" (e.g. a per-request token cap): shrink old tool output hard and retry once
                    if ("HTTP 413" in msg or "too large" in msg.lower()) and attempt == 0 and compact(messages, keep_last=3, stub=100):
                        log({"role": "system", "content": f"[request too large at turn {turn}: context compacted, retrying]"})
                        continue
                    # the provider could not parse the model's own tool call (a sampling glitch): ask again, twice at most
                    if attempt < 2 and any(k in msg for k in ("failed_generation", "tool_use_failed", "Parsing failed")):
                        log({"role": "system", "content": f"[provider could not parse the tool call at turn {turn}: retrying]"})
                        continue
                    raise
            u = resp.get("usage") or {}
            last_prompt = u.get("prompt_tokens") or 0
            cached = ((u.get("prompt_tokens_details") or {}).get("cached_tokens")
                      if isinstance(u.get("prompt_tokens_details"), dict) else u.get("cached_tokens"))
            usage.append({"model": resp.get("model") or model, "input_tokens": u.get("prompt_tokens"),
                          "output_tokens": u.get("completion_tokens"), "cached_tokens": cached,
                          "duration": round(time.time() - t0, 2), "status": "ok",
                          "usage_reported": bool(u)})
            msg = (resp.get("choices") or [{}])[0].get("message") or {}
            calls = msg.get("tool_calls") or []
            entry = {"role": "assistant", "content": msg.get("content") or ""}
            if calls:
                entry["tool_calls"] = calls
            messages.append(entry)
            log(entry)
            if not calls:
                text, finished = msg.get("content") or "", True
                break
            for c in calls:
                fn = c.get("function") or {}
                name = fn.get("name") or ""
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except ValueError:
                    args = None
                if name not in tool_names:
                    result = f"ERROR: tool '{name}' is not available to you"
                elif not isinstance(args, dict):
                    result = "ERROR: arguments were not valid JSON"
                else:
                    result = sandbox.call(name, args)
                res = {"role": "tool", "tool_call_id": c.get("id") or name, "content": result}
                messages.append(res)
                log({**res, "tool": name, "args": args if name != "write_file" else {"path": (args or {}).get("path")}})
        return {"text": text, "usage": usage, "turns": len(usage), "finished": finished}


CLAUDE_TOOLS = {"read_file": "Read", "list_files": "Glob", "search": "Grep", "write_file": "Write", "edit_file": "Edit",
                "run_command": "Bash"}


class ClaudeCodeAdapter:
    """Runs one agent as a headless Claude Code process (`claude -p`) with the user's own Claude login.

    For development and VERIFICATION of the factory only: it is refused in buildathon mode (no Claude after the
    reveal). The write scopes are enforced by factory/tools/guard.py, wired in as a PreToolUse hook through a
    generated settings file; the agent's identity comes from environment variables (FACTORY_AGENT,
    FACTORY_WORKTREE, FACTORY_ROOT) because a headless session has no subagent id. Secrets are removed from the
    child's environment. Token usage is what Claude Code reports (per model); nothing is estimated."""
    name = "claude-code"

    def __init__(self, binary=None, mode="development", timeout=None):
        if mode == "buildathon":
            raise AdapterError("configuration error: the Claude Code adapter is not allowed in buildathon mode "
                               "(free or open-weight models only after the reveal)")
        b = binary or os.environ.get("FACTORY_CLAUDE_BIN") or shutil.which("claude")
        if not b:
            raise AdapterError("configuration error: the `claude` CLI was not found on PATH (or set FACTORY_CLAUDE_BIN)")
        self.binary = list(b) if isinstance(b, (list, tuple)) else [b]
        self.mode = mode
        self.timeout = float(timeout or os.environ.get("FACTORY_LLM_TIMEOUT") or 1800)

    def validate(self, model: str) -> None:
        if not model:
            raise AdapterError("configuration error: no model name (set FACTORY_LLM_MODEL, e.g. sonnet)")

    def command(self, model: str, allowed: list[str], add_dirs, system_file: Path, settings_file: Path) -> list[str]:
        cmd = [*self.binary, "-p", "--output-format", "json", "--model", model, "--no-session-persistence",
               "--permission-mode", "acceptEdits", "--allowedTools", ",".join(allowed),
               "--disallowedTools", "Agent,Task,WebFetch,WebSearch",
               "--append-system-prompt-file", str(system_file), "--settings", str(settings_file)]
        for d in add_dirs:
            cmd += ["--add-dir", str(d)]
        return cmd

    @staticmethod
    def env(agent: str, sandbox, extra: dict) -> dict:
        env = {k: v for k, v in os.environ.items() if k not in SECRET_ENV and not k.startswith("FACTORY_LLM_")}
        env.update(getattr(sandbox, "env_extra", {}) or {})
        env.update(FACTORY_AGENT=agent, FACTORY_JOB_DIR=str(extra.get("job_dir") or ""))
        if extra.get("worktree"):
            env["FACTORY_WORKTREE"] = str(extra["worktree"])
        if extra.get("root"):
            env["FACTORY_ROOT"] = str(extra["root"])
        return env

    def _run(self, model, prompt, system, allowed, workdir, add_dirs, env, tool_scrub=lambda s: s) -> tuple[dict, float, str]:
        guard = Path(__file__).resolve().parent / "guard.py"
        settings = {"hooks": {"PreToolUse": [{"matcher": "Write|Edit|MultiEdit|NotebookEdit|Bash", "hooks": [
            {"type": "command", "command": f'"{sys.executable}" "{guard}"', "timeout": 10}]}]}}
        with tempfile.TemporaryDirectory(prefix="cab-claude-") as tmp:
            sysf, setf = Path(tmp) / "system.md", Path(tmp) / "settings.json"
            sysf.write_text(system or "You are a careful assistant.", encoding="utf-8")
            setf.write_text(json.dumps(settings), encoding="utf-8")
            cmd = self.command(model, allowed, add_dirs, sysf, setf)
            t0 = time.time()
            try:
                r = subprocess.run(cmd, input=prompt, capture_output=True, text=True, encoding="utf-8", errors="replace",
                                   cwd=str(workdir), env=env, timeout=self.timeout)
            except subprocess.TimeoutExpired:
                raise AdapterError(f"model call failed: claude timed out after {self.timeout:.0f}s")
            except OSError as e:
                raise AdapterError(f"model call failed: could not start claude: {e}")
        out = tool_scrub(r.stdout or "")
        data = None
        for chunk in (out.strip(), *reversed([ln for ln in out.splitlines() if ln.strip().startswith("{")])):
            try:
                data = json.loads(chunk)
                break
            except ValueError:
                continue
        if not isinstance(data, dict):
            raise AdapterError(f"model call failed: claude exited {r.returncode}: {tool_scrub((r.stderr or out))[:300].strip()}")
        return data, time.time() - t0, tool_scrub(r.stderr or "")

    def run_agent(self, *, agent: str, model: str, system: str, brief: str, sandbox: Sandbox, tool_names: list[str],
                  max_turns: int = 40, transcript: Path | None = None, extra: dict | None = None) -> dict:
        extra = extra or {}
        allowed = [CLAUDE_TOOLS[n] for n in tool_names if n in CLAUDE_TOOLS] or ["Read"]
        add_dirs = [d for d in sandbox.read_roots if d != sandbox.workdir]
        data, wall, err = self._run(model, brief, system, allowed, sandbox.workdir, add_dirs,
                                    self.env(agent, sandbox, extra), sandbox.scrub)
        if transcript:
            transcript.parent.mkdir(parents=True, exist_ok=True)
            with transcript.open("a", encoding="utf-8") as f:
                f.write(sandbox.scrub(json.dumps({"role": "user", "content": brief}, ensure_ascii=False)) + "\n")
                f.write(sandbox.scrub(json.dumps({"role": "assistant", "claude_code_result": data}, ensure_ascii=False)) + "\n")
        dur = (data.get("duration_ms") or wall * 1000) / 1000
        usage = []
        for i, (m, u) in enumerate((data.get("modelUsage") or {}).items()):
            usage.append({"model": m, "input_tokens": (u.get("inputTokens") or 0) + (u.get("cacheCreationInputTokens") or 0),
                          "output_tokens": u.get("outputTokens"), "cached_tokens": u.get("cacheReadInputTokens"),
                          "duration": round(dur if i == 0 else 0, 2), "status": "ok", "usage_reported": True})
        if not usage:  # nothing reported: say so, never estimate
            usage.append({"model": model, "input_tokens": None, "output_tokens": None, "cached_tokens": None,
                          "duration": round(dur, 2), "status": "ok", "usage_reported": False})
        finished = (not data.get("is_error")) and data.get("subtype") == "success"
        return {"text": data.get("result") or "", "usage": usage, "turns": data.get("num_turns") or 1, "finished": finished}

    def ping(self, model: str) -> dict:
        """One tiny request for the preflight check."""
        env = {k: v for k, v in os.environ.items() if k not in SECRET_ENV and not k.startswith("FACTORY_LLM_")}
        with tempfile.TemporaryDirectory(prefix="cab-claude-ping-") as tmp:
            data, wall, _ = self._run(model, "Reply with the single word OK", "", ["Read"], tmp, [], env)
        return {"reply": (data.get("result") or "").strip(), "seconds": wall, "ok": not data.get("is_error"),
                "models": list((data.get("modelUsage") or {}).keys())}


REPORT_RE = re.compile(r"(?is)AGENT REPORT(.*)")


def parse_report(text: str) -> dict:
    """Parse the AGENT REPORT block every skill ends with. Missing/garbled -> status None."""
    m = REPORT_RE.search(text or "")
    block = m.group(1) if m else ""
    out = {"status": None, "summary": "", "outputs": [], "issues": ""}
    for key in ("status", "summary", "outputs", "issues"):
        mm = re.search(rf"(?im)^\W*{key}\W*:\s*(.*)$", block)
        if mm:
            out[key] = mm.group(1).strip()
    st = (out["status"] or "").upper()
    st = next((s for s in ("CHANGES_REQUIRED", "PASS", "FAILED", "BLOCKED") if s in st), None)
    out["status"] = st
    out["outputs"] = [o.strip() for o in re.split(r"[,;]", out["outputs"] or "") if o.strip()]
    return out
