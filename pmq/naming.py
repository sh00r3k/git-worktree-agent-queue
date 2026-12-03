"""Short operator-facing task references. The canonical queue ID stays unchanged."""

import re

TYPES = {
    "feature": "F",
    "code": "F",
    "bug": "B",
    "fix": "B",
    "test": "T",
    "docs": "D",
    "documentation": "D",
    "refactor": "R",
    "research": "I",
    "content": "C",
    "deploy": "OPS",
    "ops": "OPS",
}
TYPE_CODES = sorted(set(TYPES.values()) | {"X"})
WORDS = re.compile(r"[^\W_]+", re.UNICODE)
SKIP = {
    "add",
    "build",
    "create",
    "implement",
    "fix",
    "test",
    "update",
    "review",
    "verify",
    "research",
    "check",
    "prepare",
    "run",
    "a",
    "an",
    "the",
    "to",
    "of",
    "for",
    "and",
    "new",
    "existing",
    "daily",
    "first",
    "short",
}


def task_label(task):
    name = task["project"].casefold()
    parts = WORDS.findall(name)
    prefix = (
        "".join(part[0] for part in parts) if len(parts) > 1 else name[:3]
    ).upper()
    kind = task["type_code"] or TYPES.get(task["kind"].casefold(), "X")
    word = task["codename"]
    if not word:
        words = WORDS.findall(task["title"])
        word = next(
            (w for w in words if w.casefold() not in SKIP and not w.isdigit()),
            next(iter(words), "Task"),
        )
    return f"{prefix}.{kind}.{word[:32]}.{task['id']}"
