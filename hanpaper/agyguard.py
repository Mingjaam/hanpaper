"""PreToolUse hook for the Antigravity CLI (agy), registered as "hanpaper-guard" in ~/.gemini/config/hooks.json.

agy runs tools (shell commands, file writes, ...) without asking in print mode, and Hanpaper hands it text from
papers, which could carry instructions. When Hanpaper starts agy it sets HANPAPER_AGY=1, and this hook then
denies every tool, except web search when HANPAPER_AGY_WEB=1 (questions with web search on). Without
HANPAPER_AGY it prints nothing, so the user's own agy sessions are not affected.

agy sends the tool call as JSON on stdin ({"toolCall": {"name": ..., "args": ...}, ...}) and reads
{"decision": "deny", "reason": ...} from stdout; the hook must exit 0.

  python agyguard.py        from source
  Hanpaper --agy-guard      bundled app
"""
import json
import os

ENV = "HANPAPER_AGY"
ENV_WEB = "HANPAPER_AGY_WEB"
WEB_TOOLS = ("search_web", "read_url_content")


def decide(payload, env):
    """The decision for one tool call: None (let agy go on as usual) or a deny object."""
    if env.get(ENV) != "1":
        return None
    try:
        name = json.loads(payload)["toolCall"]["name"]
    except (ValueError, KeyError, TypeError):
        name = None
    if isinstance(name, str) and name in WEB_TOOLS and env.get(ENV_WEB) == "1":
        return None
    return {"decision": "deny", "reason": f"Hanpaper: tools are disabled ({name or 'unknown tool'})"}


def main():
    # raw file descriptors: a windowed bundle may have no sys.stdin / sys.stdout objects
    chunks = []
    try:
        while True:
            b = os.read(0, 65536)
            if not b:
                break
            chunks.append(b)
    except OSError:
        pass
    d = decide(b"".join(chunks).decode("utf-8", "replace"), os.environ)
    if d is not None:
        try:
            os.write(1, (json.dumps(d) + "\n").encode("utf-8"))
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
