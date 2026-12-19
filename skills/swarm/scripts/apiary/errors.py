"""agy's error values and the exception every tool raises.

agy returns errors as `<sentinel>: <detail>` (fmt.Errorf("%w: ...")). The
sentinel texts below are agy's. A ToolError keeps its sentinel so
callers can test for it the way Go code uses errors.Is.
"""

from __future__ import annotations

import json

ERR_INVALID = "invalid argument"
ERR_NO_CHANNEL = "no such channel"
ERR_ARCHIVED = "channel is archived"
ERR_MAIN_CHANNEL = "every member is always in #main"
ERR_NAME_TAKEN = "name already used in this swarm"
ERR_KILLED = "member was killed"
ERR_NOT_MEMBER = "not a member of this swarm"
ERR_NOT_COORDINATOR = "only the coordinator may do this"
ERR_TOO_LARGE = "message too large; post a summary and write details to a file"
ERR_WORKER_CAP = "live worker limit reached"
ERR_RATE_LIMITED = "posting too fast; slow down and retry"


class ToolError(Exception):
    """A tool refusal; str(e) is exactly what the tool reports."""

    def __init__(self, msg: str, sentinel: str | None = None):
        super().__init__(msg)
        self.sentinel = sentinel

    def is_(self, sentinel: str) -> bool:
        return self.sentinel == sentinel


def wrap(sentinel: str, detail: str) -> ToolError:
    """fmt.Errorf("%w: <detail>", sentinel)."""
    return ToolError(f"{sentinel}: {detail}", sentinel)


def wrap_err(prefix: str, err: ToolError) -> ToolError:
    """fmt.Errorf("<prefix>: %w", err), keeping err's sentinel."""
    return ToolError(f"{prefix}: {err}", err.sentinel)


def goq(s: str) -> str:
    """Go's %q for the strings agy quotes (names, channels, models)."""
    return json.dumps(s, ensure_ascii=False)


def too_large(n: int, limit: int) -> ToolError:
    return ToolError(f"{ERR_TOO_LARGE} ({n} bytes, limit {limit})", ERR_TOO_LARGE)
