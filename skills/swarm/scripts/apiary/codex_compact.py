"""Compact one Codex thread: `python codex_compact.py <thread> <codex app-server args>`.

`codex exec` has no compaction (it sends "/compact" to the model as text), the
app server does: thread/compact/start. Prints lines like `codex exec --json`,
so that CodexAdapter.parse reads them, and {"type": "compacted"} when it is done.
"""

import json
import subprocess
import sys


def out(**kw) -> None:
    print(json.dumps(kw), flush=True)


def main(thread: str, args: list[str]) -> int:
    out(type="thread.started", thread_id=thread)
    p = subprocess.Popen(["codex", "app-server", *args], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)

    def send(method: str, **kw) -> None:
        p.stdin.write(json.dumps({"method": method, **kw}) + "\n")
        p.stdin.flush()

    try:
        send("initialize", id=1, params={"clientInfo": {"name": "apiary", "version": "1"}})
        for line in p.stdout:
            try:
                j = json.loads(line)
            except ValueError:
                continue
            params = j.get("params") or {}
            if j.get("error"):
                out(type="error", message=str(j["error"].get("message") or j["error"]))
                return 1
            if j.get("id") == 1:
                send("initialized")
                send("thread/resume", id=2, params={"threadId": thread, "excludeTurns": True})
            elif j.get("id") == 2:
                send("thread/compact/start", id=3, params={"threadId": thread})
            elif j.get("method") == "turn/completed":
                turn = params.get("turn") or {}
                if turn.get("status") == "completed":
                    out(type="compacted")
                    return 0
                out(type="error", message=str((turn.get("error") or {}).get("message") or turn.get("status")))
                return 1
        out(type="error", message="codex app-server exited before the thread was compacted")
        return 1
    finally:
        p.terminate()
        p.wait()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], sys.argv[2:]))
