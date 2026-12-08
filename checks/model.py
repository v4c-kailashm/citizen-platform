from dataclasses import dataclass


@dataclass
class Result:
    id: str
    name: str
    level: str      # "error" blocks the merge; "warn" is shown but does not block
    ok: bool
    detail: str = ""
    fix: str = ""
