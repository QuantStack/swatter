"""Turning Python values into a tree of variables (resolvers)."""

from __future__ import annotations

from dataclasses import dataclass
from itertools import islice
from types import FrameType
from typing import Any, Optional

from .frames import save_locals
from .protocol import DebugError

MAX_CHILDREN = 300
_SCALARS = (type(None), bool, int, float, complex, str, bytes, bytearray)

Child = tuple[str, Any, str]  # (name, value, evaluateName)


@dataclass
class Node:
    """What a variablesReference points to: a scope or a value to expand."""

    kind: str  # "locals" | "globals" | "value"
    frame: Optional[FrameType]  # context for evaluations / setVariable
    value: Any = None
    evaluate_name: str = ""


def safe_repr(value: Any, limit: int = 1000) -> str:
    try:
        text = repr(value)
    except Exception as e:
        text = f"<repr failed: {type(e).__name__}: {e}>"
    return text if len(text) <= limit else text[: limit - 3] + "..."


def has_children(value: Any) -> bool:
    if isinstance(value, _SCALARS):
        return False
    if isinstance(value, (dict, list, tuple, set, frozenset)):
        return len(value) > 0
    return bool(_attribute_names(value))


def children(node: Node) -> list[Child]:
    if node.kind == "locals":
        return [(k, v, k) for k, v in islice(node.frame.f_locals.items(), MAX_CHILDREN)]
    if node.kind == "globals":
        items = ((k, v) for k, v in node.frame.f_globals.items() if not k.startswith("__"))
        return [(k, v, k) for k, v in islice(items, MAX_CHILDREN)]
    return _resolve(node.value, node.evaluate_name)


def set_child(node: Node, name: str, new_value: Any) -> None:
    if node.kind == "locals":
        node.frame.f_locals[name] = new_value
        save_locals(node.frame)
    elif node.kind == "globals":
        node.frame.f_globals[name] = new_value
    elif isinstance(node.value, dict):
        key = next((k for k in node.value if repr(k) == name), _MISSING)
        if key is _MISSING:
            raise DebugError(f"no key {name}")
        node.value[key] = new_value
    elif isinstance(node.value, list):
        node.value[int(name)] = new_value
    elif isinstance(node.value, (tuple, set, frozenset)):
        raise DebugError(f"{type(node.value).__name__} is immutable")
    else:
        setattr(node.value, name, new_value)


# ---------------------------------------------------------------- resolvers

_MISSING = object()


def _resolve(value: Any, parent: str) -> list[Child]:
    if isinstance(value, dict):
        items = [(repr(k), v, f"{parent}[{k!r}]") for k, v in islice(value.items(), MAX_CHILDREN)]
    elif isinstance(value, (list, tuple)):
        items = [(str(i), v, f"{parent}[{i}]") for i, v in enumerate(islice(value, MAX_CHILDREN))]
    elif isinstance(value, (set, frozenset)):
        items = [(str(i), v, "") for i, v in enumerate(islice(value, MAX_CHILDREN))]
    else:
        return [(n, _getattr(value, n), f"{parent}.{n}") for n in _attribute_names(value)[:MAX_CHILDREN]]
    return [("len()", len(value), f"len({parent})")] + items


def _attribute_names(value: Any) -> list[str]:
    try:
        names = dir(value)
    except Exception:
        return []
    return [n for n in names if not n.startswith("__") and not callable(_getattr(value, n))]


def _getattr(value: Any, name: str) -> Any:
    try:
        return getattr(value, name)
    except Exception as e:
        return f"<error: {type(e).__name__}: {e}>"
