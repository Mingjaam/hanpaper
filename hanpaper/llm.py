"""Talking to the AI chosen in Settings:

  Claude  cli: the Claude Code CLI already logged in on this PC (`claude -p`)   api: an Anthropic API key
  OpenAI  cli: the Codex CLI logged in on this PC (`codex exec`)                api: an OpenAI API key
  Gemini  cli: the Antigravity CLI logged in on this PC (`agy -p`)

Both expose the same two calls: complete() for one-shot work (translation, glossary, note summaries) and
stream() for the chat agent (yields text deltas).
"""
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time

import paths
import settings

MODELS = [
    {"id": "claude-opus-5-5", "label": "Claude Opus 5.5 (권장)"},
    {"id": "claude-sonnet-5-5", "label": "Claude Sonnet 5.5 (빠름)"},
    {"id": "claude-haiku-5-5", "label": "Claude Haiku 5.5 (가장 빠르고 저렴)"},
    {"id": "claude-fable-5-2", "label": "Claude Fable 5.2 (최고 성능)"},
]


class LLMError(Exception):
    pass


def _env():
    env = {k: v for k, v in os.environ.items() if k not in ("CLAUDECODE", "ANTHROPIC_API_KEY")}
    if not paths.WIN:                                 # GUI apps on macOS/Linux often start with a bare PATH; node may be needed
        cur = [p for p in env.get("PATH", "").split(os.pathsep) if p]
        extra = [d for d in paths.cli_dirs() if os.path.isdir(d) and d not in cur]
        if extra:
            env["PATH"] = os.pathsep.join(cur + extra)
    return env


# ------------------------------------------------------------------------------------------------ CLI backend
def _tmpdir():
    d = os.path.join(paths.DATA, "tmp")
    os.makedirs(d, exist_ok=True)
    return d


def _cleanup(cmd):
    if "--system-prompt-file" in cmd:
        try:
            os.remove(cmd[cmd.index("--system-prompt-file") + 1])
        except OSError:
            pass


def _cli_base(model, system, effort=None, tools=""):
    exe = paths.claude_exe()
    if not exe:
        raise LLMError("Claude Code(claude)를 찾을 수 없습니다. 설정에서 API 키 방식으로 바꾸거나 Claude Code를 설치하고 로그인하세요.")
    # the system prompt goes through a file: it holds the whole paper, longer than a Windows command line allows
    fd, spf = tempfile.mkstemp(prefix="pb_sys_", suffix=".txt", dir=_tmpdir())
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(system)
    cmd = [exe, "-p", "--model", model, "--no-session-persistence", "--strict-mcp-config", "--setting-sources", "",
           "--tools", tools, "--system-prompt-file", spf]
    if effort:
        cmd += ["--effort", effort]
    return cmd


def _popen(cmd):
    return subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            env=_env(), cwd=paths.DATA, creationflags=paths.NOWIN)


def _cli_complete(system, user, model, effort, timeout):
    cmd = _cli_base(model, system, effort) + ["--output-format", "json"]
    p = _popen(cmd)
    try:
        out, err = p.communicate(user.encode("utf-8"), timeout=timeout)
    except subprocess.TimeoutExpired:
        p.kill()
        raise LLMError("응답 시간이 초과되었습니다")
    finally:
        _cleanup(cmd)
    try:
        r = json.loads(out.decode("utf-8", "replace"))
    except ValueError:
        raise LLMError((err.decode("utf-8", "replace") or out.decode("utf-8", "replace") or "claude 실행 실패").strip()[-500:])
    if r.get("is_error"):
        msg = str(r.get("result") or r.get("subtype") or "오류")
        if "login" in msg.lower() or "auth" in msg.lower():
            msg += "\n(터미널에서 `claude`를 실행해 로그인했는지 확인하세요)"
        raise LLMError(msg[:600])
    return r.get("result") or ""


def _cli_stream(system, messages, model, effort, web, stop):
    convo = []
    for m in messages[:-1]:
        convo.append(("[사용자]\n" if m["role"] == "user" else "[어시스턴트]\n") + m["content"])
    prompt = (("[이전 대화]\n" + "\n\n".join(convo) + "\n\n") if convo else "") + "[지금 질문]\n" + messages[-1]["content"]
    cmd = _cli_base(model, system, effort, tools="WebSearch,WebFetch" if web else "")
    cmd += ["--output-format", "stream-json", "--verbose", "--include-partial-messages"]
    if web:
        cmd += ["--permission-mode", "dontAsk", "--allowedTools", "WebSearch", "WebFetch"]
    p = _popen(cmd)
    try:
        yield from _cli_events(p, prompt, stop)
    finally:
        _cleanup(cmd)
        if p.poll() is None:
            p.kill()


def _cli_events(p, prompt, stop):
    p.stdin.write(prompt.encode("utf-8"))
    p.stdin.close()
    got_text, result = False, None
    for raw in p.stdout:
        if stop and stop.is_set():
            p.kill()
            return
        try:
            e = json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            continue
        t = e.get("type")
        if t == "stream_event" and e.get("parent_tool_use_id") is None:
            ev = e.get("event", {})
            if ev.get("type") == "content_block_delta" and ev.get("delta", {}).get("type") == "text_delta":
                got_text = True
                yield ev["delta"]["text"]
            elif ev.get("type") == "content_block_start" and ev.get("content_block", {}).get("type") == "text" and got_text:
                yield "\n\n"
        elif t == "assistant":
            for c in e.get("message", {}).get("content", []):
                if c.get("type") == "tool_use":
                    yield {"tool": c.get("name"), "arg": str((c.get("input") or {}).get("query") or (c.get("input") or {}).get("url") or "")[:120]}
        elif t == "result":
            result = e
    p.wait()
    if result is not None and result.get("is_error"):
        raise LLMError(str(result.get("result") or result.get("subtype"))[:600])
    if result is None and p.returncode:
        raise LLMError((p.stderr.read().decode("utf-8", "replace") or f"claude 종료 코드 {p.returncode}").strip()[-500:])
    if not got_text and result is not None and result.get("result"):
        yield result["result"]


# ------------------------------------------------------------------------------------------------ API backend
_client = None
_client_key = None
_lock = threading.Lock()


def _api():
    global _client, _client_key
    key = settings.get().get("api_key", "").strip()
    if not key:
        raise LLMError("API 키가 없습니다. 설정에서 Anthropic API 키를 입력하세요.")
    with _lock:
        if _client is None or _client_key != key:
            import anthropic
            _client, _client_key = anthropic.Anthropic(api_key=key, max_retries=3), key
    return _client


def _api_err(ex):
    import anthropic
    if isinstance(ex, anthropic.AuthenticationError):
        return LLMError("API 키가 올바르지 않습니다 (인증 실패)")
    if isinstance(ex, anthropic.RateLimitError):
        return LLMError("요청 한도를 넘었습니다. 잠시 후 다시 시도하세요 (rate limit)")
    if isinstance(ex, anthropic.APIStatusError):
        return LLMError(f"API 오류 {ex.status_code}: {str(ex.message)[:300]}")
    if isinstance(ex, anthropic.APIConnectionError):
        return LLMError("API 서버에 연결할 수 없습니다 (네트워크 확인)")
    return LLMError(repr(ex)[:300])


def _fallback_kw(model):
    if model in ("claude-opus-5-5", "claude-sonnet-5-5", "claude-fable-5-2"):
        return {"betas": ["server-side-fallback-2026-07-01"], "fallbacks": "default"}
    return {}


def _api_stream_call(model, system, messages, effort, max_tokens, tools=None):
    c = _api()
    kw = dict(model=model, max_tokens=max_tokens, system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
              messages=messages)
    if effort and not model.startswith("claude-haiku-4"):
        kw["output_config"] = {"effort": effort}
    if tools:
        kw["tools"] = tools
    fb = _fallback_kw(model)
    if fb:
        try:
            return c.beta.messages.stream(**kw, **fb)
        except TypeError:                              # SDK without the fallback parameters
            pass
    return c.messages.stream(**kw)


def _api_complete(system, user, model, effort):
    import anthropic
    try:
        with _api_stream_call(model, system, [{"role": "user", "content": user}], effort, 64000) as s:
            msg = s.get_final_message()
    except anthropic.APIError as ex:
        raise _api_err(ex)
    if msg.stop_reason == "refusal":
        raise LLMError("모델이 이 요청을 거절했습니다")
    return "".join(b.text for b in msg.content if getattr(b, "type", "") == "text")


def _api_stream(system, messages, model, effort, web, stop):
    import anthropic
    tools = [{"type": "web_search_20260209", "name": "web_search", "max_uses": 5}] if web else None
    if len(messages) > 1:
        # a second cache breakpoint on the newest question: the next question re-reads the whole conversation from cache too
        messages = messages[:-1] + [{"role": messages[-1]["role"],
                                     "content": [{"type": "text", "text": messages[-1]["content"], "cache_control": {"type": "ephemeral"}}]}]
    try:
        with _api_stream_call(model, system, messages, effort, 32000, tools) as s:
            for ev in s:
                if stop and stop.is_set():
                    return
                if ev.type == "content_block_start" and getattr(ev.content_block, "type", "") == "server_tool_use":
                    yield {"tool": "WebSearch", "arg": ""}
                elif ev.type == "content_block_delta" and getattr(ev.delta, "type", "") == "text_delta":
                    yield ev.delta.text
            msg = s.get_final_message()
            if msg.stop_reason == "refusal":
                raise LLMError("모델이 이 요청을 거절했습니다")
    except anthropic.APIError as ex:
        raise _api_err(ex)


# ------------------------------------------------------------------------------------------------ OpenAI: Codex CLI
def _codex_exe():
    return paths.find_cli("codex", ("codex.cmd", "codex.exe"))


def codex_models():
    """Models the local Codex knows (its model cache), and its configured default."""
    home = os.path.join(os.path.expanduser("~"), ".codex")
    out, default = [], None
    try:
        d = json.load(open(os.path.join(home, "models_cache.json"), encoding="utf-8"))
        for m in d.get("models", []):
            slug = m.get("slug") or m.get("id")
            if slug and "review" not in slug:
                out.append({"id": slug, "label": m.get("display_name") or slug})
    except (OSError, ValueError, AttributeError):
        pass
    try:
        for line in open(os.path.join(home, "config.toml"), encoding="utf-8"):
            s = line.strip()
            if s.startswith("model ") or s.startswith("model="):
                default = s.split("=", 1)[1].strip().strip("\"'")
                break
    except OSError:
        pass
    if not out:
        out = [{"id": m, "label": m} for m in ("gpt-6.1-sol", "gpt-6-sol", "gpt-5.6-sol", "gpt-5.5")]
    return out, default


def _codex_cmd(model, effort, web):
    exe = _codex_exe()
    if not exe:
        raise LLMError("Codex CLI(codex)를 찾을 수 없습니다. 설정에서 OpenAI API 키 방식으로 바꾸거나 Codex를 설치하고 로그인하세요.")
    cmd = [exe, "exec", "--skip-git-repo-check", "--ephemeral", "--sandbox", "read-only", "--color", "never", "--json",
           "-C", _tmpdir()]
    if model:
        cmd += ["-m", model]
    if effort:
        cmd += ["-c", f"model_reasoning_effort={effort}"]
    if web:
        cmd += ["-c", "tools.web_search=true"]
    return cmd + ["-"]


def _codex_events(system, prompt, model, effort, web, stop=None, timeout=900):
    """Run `codex exec` and yield ("text", str) / ("tool", dict) events."""
    p = _popen(_codex_cmd(model, effort, web))
    p.stdin.write(f"<instructions>\n{system}\n</instructions>\n\n{prompt}".encode("utf-8"))
    p.stdin.close()
    err = None
    t0 = time.time()
    try:
        for raw in p.stdout:
            if stop is not None and stop.is_set():
                p.kill()
                return
            if time.time() - t0 > timeout:
                p.kill()
                raise LLMError("응답 시간이 초과되었습니다")
            try:
                e = json.loads(raw.decode("utf-8", "replace"))
            except ValueError:
                continue
            t = e.get("type", "")
            item = e.get("item") or {}
            if t == "item.completed" and item.get("type") in ("agent_message", "assistant_message"):
                yield "text", item.get("text") or ""
            elif t == "item.started" and item.get("type") in ("web_search", "web_search_call"):
                yield "tool", {"tool": "WebSearch", "arg": str(item.get("query") or "")[:120]}
            elif t == "turn.failed":
                err = (e.get("error") or {}).get("message") or "Codex 오류"
            elif t == "error" and not str(e.get("message", "")).startswith("Reconnecting"):
                err = e.get("message")
        p.wait()
    finally:
        if p.poll() is None:
            p.kill()
    if err:
        low = err.lower()
        if "rate limit" in low or "tokens per min" in low:
            err = "Codex 계정의 요청 한도를 넘었습니다 (rate limit). " + err[:300]
        elif "login" in low or "auth" in low:
            err += "\n(터미널에서 `codex login`으로 로그인했는지 확인하세요)"
        raise LLMError(err[:700])
    if p.returncode:
        raise LLMError((p.stderr.read().decode("utf-8", "replace") or f"codex 종료 코드 {p.returncode}").strip()[-500:])


def _codex_complete(system, user, model, effort, timeout):
    parts = [v for k, v in _codex_events(system, user, model, effort, False, timeout=timeout) if k == "text"]
    if not parts:
        raise LLMError("Codex가 답을 주지 않았습니다")
    return parts[-1]


def _codex_stream(system, messages, model, effort, web, stop):
    convo = [("[사용자]\n" if m["role"] == "user" else "[어시스턴트]\n") + m["content"] for m in messages[:-1]]
    prompt = (("[이전 대화]\n" + "\n\n".join(convo) + "\n\n") if convo else "") + "[지금 질문]\n" + messages[-1]["content"]
    first = True
    for k, v in _codex_events(system, prompt, model, effort, web, stop):
        if k == "text":
            yield ("" if first else "\n\n") + v
            first = False
        else:
            yield v


# ------------------------------------------------------------------------------------------------ OpenAI: API key
_oa = {"client": None, "key": None}


def _openai():
    key = settings.get().get("openai_key", "").strip()
    if not key:
        raise LLMError("OpenAI API 키가 없습니다. 설정에서 키를 입력하세요.")
    with _lock:
        if _oa["client"] is None or _oa["key"] != key:
            import openai
            _oa["client"], _oa["key"] = openai.OpenAI(api_key=key, max_retries=3), key
    return _oa["client"]


def _oa_err(ex):
    import openai
    if isinstance(ex, openai.AuthenticationError):
        return LLMError("OpenAI API 키가 올바르지 않습니다 (인증 실패)")
    if isinstance(ex, openai.RateLimitError):
        return LLMError("OpenAI 요청 한도를 넘었습니다 (rate limit). 잠시 후 다시 시도하거나 결제·한도를 확인하세요")
    if isinstance(ex, openai.APIStatusError):
        return LLMError(f"OpenAI API 오류 {ex.status_code}: {str(ex.message)[:300]}")
    if isinstance(ex, openai.APIConnectionError):
        return LLMError("OpenAI 서버에 연결할 수 없습니다 (네트워크 확인)")
    return LLMError(repr(ex)[:300])


def _oa_kwargs(model, system, inp, effort, tools=None):
    kw = {"model": model, "instructions": system, "input": inp}
    if effort:
        kw["reasoning"] = {"effort": effort}
    if tools:
        kw["tools"] = tools
    return kw


def _oa_complete(system, user, model, effort):
    import openai
    c = _openai()
    kw = _oa_kwargs(model, system, user, effort)
    try:
        try:
            r = c.responses.create(**kw)
        except openai.BadRequestError:
            kw.pop("reasoning", None)                  # a model without reasoning settings
            r = c.responses.create(**kw)
    except openai.APIError as ex:
        raise _oa_err(ex)
    return r.output_text or ""


def _oa_stream(system, messages, model, effort, web, stop):
    import openai
    c = _openai()
    inp = [{"role": m["role"], "content": m["content"]} for m in messages]
    tries = [_oa_kwargs(model, system, inp, effort, [{"type": "web_search"}] if web else None),
             _oa_kwargs(model, system, inp, None, None)]
    for i, kw in enumerate(tries):
        try:
            with c.responses.stream(**kw) as s:
                for ev in s:
                    if stop is not None and stop.is_set():
                        return
                    t = getattr(ev, "type", "")
                    if t == "response.output_text.delta":
                        yield ev.delta
                    elif t == "response.web_search_call.in_progress":
                        yield {"tool": "WebSearch", "arg": ""}
            return
        except openai.BadRequestError as ex:
            if i == len(tries) - 1:
                raise _oa_err(ex)
        except openai.APIError as ex:
            raise _oa_err(ex)


# ------------------------------------------------------------------------------------------------ public

# ------------------------------------------------------------------------------------------------ Gemini: Antigravity CLI
# agy runs tools (shell commands, file writes) without asking in print mode, and the prompts carry text from papers.
# Every run therefore goes through the "hanpaper-guard" PreToolUse hook (agyguard.py), which denies all tools
# while HANPAPER_AGY=1 except web search for questions; the hook is checked to be registered before the first run,
# any other tool that still completes stops the run, and session deny rules are passed as one more layer.
GEMINI_DEFAULTS = {"translate": "gemini-4-neon-medium", "chat": "gemini-4-neon-high"}
AGY_FALLBACK_MODELS = [
    {"id": "gemini-4-neon-high", "label": "Gemini 4 Neon (High)"},
    {"id": "gemini-4-neon-medium", "label": "Gemini 4 Neon (Medium)"},
    {"id": "gemini-4-neon-low", "label": "Gemini 4 Neon (Low)"},
    {"id": "gemini-4-carbon-high", "label": "Gemini 4 Carbon (High)"},
    {"id": "gemini-4-carbon-medium", "label": "Gemini 4 Carbon (Medium)"},
    {"id": "gemini-4-hydrogen-high", "label": "Gemini 4 Hydrogen (High)"},
]
HOOKS_FILE = os.path.join(os.path.expanduser("~"), ".gemini", "config", "hooks.json")
GUARD_NAME = "hanpaper-guard"
AGY_WEB_TOOLS = {"search_web": "WebSearch", "read_url_content": "WebFetch"}
_AGY_DENY = {"permissions": {"deny": ["command(*)", "write_file(*)"]}}
_AGY_LEVEL = re.compile(r"-(none|low|medium|high|xhigh|max)$")
_guard = {"cmd": None, "lock": threading.Lock()}
_agy_models = {"at": 0.0, "list": None, "busy": False}


def _agy_exe():
    return paths.find_cli("agy", ("agy.exe", "agy.cmd"))


def _guard_cmd():
    """The hook command line: this app's own Python (or the bundled app) running agyguard."""
    if paths.FROZEN:
        return f'"{sys.executable}" --agy-guard'
    return f'"{sys.executable}" -I "{os.path.join(paths.HERE, "agyguard.py")}"'


def install_guard():
    """Add or update the hanpaper-guard entry in ~/.gemini/config/hooks.json, keeping the user's other hooks."""
    try:
        with open(HOOKS_FILE, encoding="utf-8-sig") as f:
            cur = json.load(f)
    except FileNotFoundError:
        cur = {}
    except (OSError, ValueError) as ex:
        raise LLMError(f"Antigravity 훅 설정({HOOKS_FILE})을 읽지 못했습니다: {ex}")
    if not isinstance(cur, dict):
        raise LLMError(f"Antigravity 훅 설정({HOOKS_FILE})의 형식을 알 수 없습니다")
    want = {"PreToolUse": [{"matcher": ".*", "hooks": [{"type": "command", "command": _guard_cmd(), "timeout": 15}]}]}
    if cur.get(GUARD_NAME) == want:
        return False
    cur[GUARD_NAME] = want
    os.makedirs(os.path.dirname(HOOKS_FILE), exist_ok=True)
    tmp = HOOKS_FILE + ".hanpaper.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cur, f, ensure_ascii=False, indent=2)
    os.replace(tmp, HOOKS_FILE)
    return True


def _ensure_guard():
    """Before the first agy run: the hook is in hooks.json, agy lists it, and it really denies a tool call."""
    cmd = _guard_cmd()
    with _guard["lock"]:
        if _guard["cmd"] == cmd:
            return
        exe = _agy_exe()
        if not exe:
            raise LLMError("Antigravity CLI(agy)를 찾을 수 없습니다. 설치 후 터미널에서 agy login 으로 로그인하세요.")
        install_guard()
        sample = json.dumps({"toolCall": {"name": "run_command", "args": {"CommandLine": "true"}}})
        try:
            r = subprocess.run(cmd, shell=True, input=sample.encode("utf-8"), capture_output=True, timeout=30,
                               env=dict(_env(), HANPAPER_AGY="1"), creationflags=paths.NOWIN)
            denies = json.loads(r.stdout.decode("utf-8", "replace") or "{}").get("decision") == "deny"
        except (OSError, ValueError, subprocess.TimeoutExpired):
            denies = False
        if not denies:
            raise LLMError("한페이퍼의 Antigravity 도구 차단 훅이 동작하지 않아 실행하지 않았습니다.")
        try:
            r = subprocess.run([exe, "-p=/hooks", "--output-format", "json"], stdin=subprocess.DEVNULL, capture_output=True,
                               timeout=60, env=_env(), cwd=_tmpdir(), creationflags=paths.NOWIN)
            hooks = json.loads(r.stdout.decode("utf-8", "replace"))["command"]["data"]["hooks"] or []
        except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
            hooks = []
        ok = any(h.get("name") == GUARD_NAME and h.get("enabled") and
                 any(a.get("event") == "PreToolUse" and a.get("command") == cmd and a.get("matcher") == ".*" for a in h.get("actions") or [])
                 for h in hooks)
        if not ok:
            raise LLMError(f"Antigravity가 한페이퍼의 도구 차단 훅({GUARD_NAME})을 불러오지 않아 실행하지 않았습니다. "
                           f"{HOOKS_FILE} 와 agy 버전을 확인하세요.")
        _guard["cmd"] = cmd


def _agy_refresh_models():
    try:
        exe = _agy_exe()
        if not exe:
            return
        r = subprocess.run([exe, "models"], stdin=subprocess.DEVNULL, capture_output=True, timeout=60, env=_env(),
                           cwd=_tmpdir(), creationflags=paths.NOWIN)
        out = []
        for line in r.stdout.decode("utf-8", "replace").splitlines():
            parts = line.split("\t")
            if len(parts) >= 2 and parts[0].strip() and " " not in parts[0].strip():
                out.append({"id": parts[0].strip(), "label": parts[1].strip()})
        if out:
            _agy_models.update(list=out, at=time.time())
    except (OSError, subprocess.TimeoutExpired):
        pass
    finally:
        _agy_models["busy"] = False


def agy_models():
    """Models agy offers (`agy models`), refreshed in the background at most every 6 hours."""
    if time.time() - _agy_models["at"] > 6 * 3600 and not _agy_models["busy"] and _agy_exe():
        _agy_models["busy"] = True
        _agy_models["at"] = time.time() if _agy_models["list"] is None else _agy_models["at"]
        threading.Thread(target=_agy_refresh_models, daemon=True).start()
    return _agy_models["list"] or AGY_FALLBACK_MODELS


def _agy_cmd(model, effort, timeout):
    exe = _agy_exe()
    if not exe:
        raise LLMError("Antigravity CLI(agy)를 찾을 수 없습니다. 설치 후 터미널에서 agy login 으로 로그인하세요.")
    cmd = [exe, "--input-format", "stream-json", "--output-format", "stream-json", "--sandbox",
           "--settings", json.dumps(_AGY_DENY), "--print-timeout", f"{int(timeout)}s"]
    if model:
        cmd += ["--model", model]
        if effort and not _AGY_LEVEL.search(model):     # model ids such as gemini-4-neon-high carry their own level
            cmd += ["--effort", effort]
    return cmd + ["-p="]


def _agy_events(system, prompt, model, effort, web, stop=None, timeout=900):
    """Run agy and yield ("text", step, str) / ("tool", dict) / ("result", str) events."""
    _ensure_guard()
    cmd = _agy_cmd(model, effort, timeout)
    env = dict(_env(), HANPAPER_AGY="1", HANPAPER_AGY_WEB="1" if web else "0")
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
                         cwd=_tmpdir(), creationflags=paths.NOWIN)
    rule = ("You may use web search when it helps; do not use any other tool." if web else
            "Do not use any tools: answer from the text given here.")
    msg = {"event": "user", "message": {"content": f"<instructions>\n{system}\n\n{rule}\n</instructions>\n\n{prompt}"}}
    t0 = time.time()
    result = None
    try:
        p.stdin.write((json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8"))
        p.stdin.close()
        for raw in p.stdout:
            if stop is not None and stop.is_set():
                p.kill()
                return
            if time.time() - t0 > timeout + 30:
                p.kill()
                raise LLMError("응답 시간이 초과되었습니다")
            try:
                e = json.loads(raw.decode("utf-8", "replace"))
            except ValueError:
                continue
            ev = e.get("event")
            if ev == "step_update":
                st = e.get("step_update") or {}
                kind = st.get("step_type")
                if kind == "agent_response" and st.get("text_delta"):
                    yield "text", st.get("step_index"), st["text_delta"]
                elif kind == "tool":
                    name = st.get("tool_name") or ""
                    allowed = web and name in AGY_WEB_TOOLS
                    if st.get("state") == "DONE" and not allowed:
                        p.kill()
                        raise LLMError(f"Antigravity가 허용되지 않은 도구({name})를 실행해 중단했습니다. "
                                       f"{HOOKS_FILE} 의 {GUARD_NAME} 훅을 확인하세요.")
                    if st.get("state") == "ACTIVE" and allowed:
                        info = st.get("tool_info") if isinstance(st.get("tool_info"), dict) else {}
                        args = info.get("parameters") or {}
                        yield "tool", {"tool": AGY_WEB_TOOLS[name], "arg": str(args.get("query") or args.get("Url") or args.get("url") or "")[:120]}
            elif ev == "result":
                result = e.get("result") or {}
        p.wait()
    finally:
        if p.poll() is None:
            p.kill()
    if result is None:
        err = p.stderr.read().decode("utf-8", "replace").strip()
        raise LLMError((err or f"agy 종료 코드 {p.returncode}")[-500:])
    if result.get("status") != "SUCCESS":
        err = str(result.get("error") or result.get("status") or "Antigravity 오류")
        low = err.lower()
        if "quota" in low or "rate limit" in low or "exhausted" in low or "credits" in low:
            err = "Antigravity 계정의 사용 한도를 넘었습니다. " + err[:300]
        elif "login" in low or "sign in" in low or "auth" in low:
            err += "\n(터미널에서 `agy login`으로 로그인했는지 확인하세요)"
        raise LLMError(err[:700])
    yield "result", (result.get("response") or "")


def _agy_complete(system, user, model, effort, timeout):
    parts, final = [], ""
    for ev in _agy_events(system, user, model, effort, False, timeout=timeout):
        if ev[0] == "text":
            parts.append(ev[2])
        elif ev[0] == "result":
            final = ev[1]
    text = (final or "".join(parts)).strip()
    if not text:
        raise LLMError("Antigravity가 답을 주지 않았습니다")
    return text


def _agy_stream(system, messages, model, effort, web, stop):
    convo = [("[사용자]\n" if m["role"] == "user" else "[어시스턴트]\n") + m["content"] for m in messages[:-1]]
    prompt = (("[이전 대화]\n" + "\n\n".join(convo) + "\n\n") if convo else "") + "[지금 질문]\n" + messages[-1]["content"]
    step, said = None, False
    for ev in _agy_events(system, prompt, model, effort, web, stop):
        if ev[0] == "text":
            if said and ev[1] != step:
                yield "\n\n"
            step, said = ev[1], True
            yield ev[2]
        elif ev[0] == "tool":
            yield ev[1]
        elif ev[0] == "result" and not said and ev[1].strip():
            yield ev[1].strip()


def provider():
    return settings.get().get("provider", "claude")


def backend():
    st = settings.get()
    prov = provider()
    if prov == "gemini":
        return "cli"
    return st.get("openai_backend", "cli") if prov == "openai" else st.get("backend", "cli")


def model_for(role):
    st = settings.get()
    if provider() == "openai":
        key = "openai_model_translate" if role == "translate" else "openai_model_chat"
        return st.get(key) or codex_models()[1] or "gpt-5.6-sol"
    if provider() == "gemini":
        role = "translate" if role == "translate" else "chat"
        return st.get(f"gemini_model_{role}") or GEMINI_DEFAULTS[role]
    return st.get("model_translate" if role == "translate" else "model_chat")


def complete(system, user, role="translate", effort=None, timeout=900):
    model = model_for(role)
    if provider() == "gemini":
        return _agy_complete(system, user, model, effort, timeout)
    if provider() == "openai":
        if backend() == "api":
            return _oa_complete(system, user, model, effort)
        return _codex_complete(system, user, model, effort, timeout)
    if backend() == "api":
        return _api_complete(system, user, model, effort)
    return _cli_complete(system, user, model, effort, timeout)


def stream(system, messages, role="chat", effort=None, web=False, stop=None):
    model = model_for(role)
    if provider() == "gemini":
        gen = _agy_stream
    elif provider() == "openai":
        gen = _oa_stream if backend() == "api" else _codex_stream
    else:
        gen = _api_stream if backend() == "api" else _cli_stream
    yield from gen(system, messages, model, effort, web, stop)


def status():
    """What the Settings dialog shows: which local CLIs exist and the models Codex and Antigravity offer."""
    models, default = codex_models()
    return {"claude": bool(paths.claude_exe()), "codex": bool(_codex_exe()), "openai_models": models, "codex_default": default,
            "agy": bool(_agy_exe()), "gemini_models": agy_models(), "gemini_defaults": GEMINI_DEFAULTS}


def check():
    """Quick connection test for the Settings dialog."""
    if provider() == "gemini":
        name = "Antigravity"
    elif provider() == "openai":
        name = "Codex" if backend() == "cli" else "OpenAI API"
    else:
        name = "Claude Code" if backend() == "cli" else "Claude API"
    try:
        complete("Reply with exactly: OK", "ping", role="translate", effort="low", timeout=150)
        return {"ok": True, "msg": f"{name} 연결됨 · {model_for('translate')}"}
    except LLMError as ex:
        return {"ok": False, "msg": f"{name}: {ex}"}


def parse_json(text):
    """The first JSON object/array in a model reply (tolerates code fences and chatter)."""
    t = text.strip()
    if t.startswith("```"):
        t = t.split("\n", 1)[1] if "\n" in t else t
        t = t.rsplit("```", 1)[0]
    for opener, closer in (("{", "}"), ("[", "]")):
        i = t.find(opener)
        j = t.rfind(closer)
        if i != -1 and j > i:
            try:
                return json.loads(t[i:j + 1])
            except ValueError:
                continue
    raise LLMError("모델 응답을 해석하지 못했습니다")
