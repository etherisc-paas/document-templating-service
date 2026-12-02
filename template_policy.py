"""What a template may contain.

Templates are untrusted input: in November 2026 an attacker uploaded Word templates whose Jinja code reached `os.popen` through
`cycler.__init__.__globals__` (the sandbox in core.build_jinja_env stops that; this module makes sure such a template is not even
accepted). Real templates need very little: `{{ field }}`, `{{ item.field }}`, loops over lists (`{%tr for ... %}`, `{%p for ... %}`)
and simple conditions. Everything else is refused before anything is rendered:

* no calls (no `range()`, `dict()`, methods), no macros, imports, includes, inheritance, `set`, `with`, filter blocks
* no names or attributes that start with an underscore, no Jinja globals (cycler, joiner, namespace, lipsum, range, dict, self)
* only a short list of harmless filters and tests
* no `*` and `**` (a template must not be able to build huge strings or numbers), no dict literals
* bounded size and nesting

The policy is a whitelist over the Jinja syntax tree (jinja2.nodes), so a construct that is not listed is refused, whatever it is.
It runs inside `PolicyEnvironment._parse`, i.e. for every piece of template source that docxtpl hands to Jinja (document, headers,
footers). TEMPLATE_POLICY=enforce (default) | audit (log only, for a roll-out) | off.
"""
from __future__ import annotations

import logging
import os
from typing import Any, Dict, List, Tuple

from jinja2 import nodes
from jinja2.exceptions import TemplateError
from jinja2.sandbox import ImmutableSandboxedEnvironment

logger = logging.getLogger("template_policy")


def _csv(name: str, default: str) -> frozenset:
    return frozenset(x.strip() for x in os.environ.get(name, default).split(",") if x.strip())


ALLOWED_FILTERS = _csv("TEMPLATE_ALLOWED_FILTERS", "default,d,length,count,upper,lower,title,capitalize,trim,round,abs,int,float,string")
ALLOWED_TESTS = _csv("TEMPLATE_ALLOWED_TESTS", "defined,undefined,none,string,number,integer,float,odd,even,divisibleby,iterable,mapping,sequence,true,false,eq,ne,lt,le,gt,ge")
FORBIDDEN_NAMES = frozenset({"cycler", "joiner", "namespace", "lipsum", "range", "dict", "self", "config", "request", "session", "g"})
MAX_NODES = int(os.environ.get("TEMPLATE_MAX_NODES", "20000"))
MAX_DEPTH = int(os.environ.get("TEMPLATE_MAX_DEPTH", "30"))
MAX_LOOP_DEPTH = int(os.environ.get("TEMPLATE_MAX_LOOP_DEPTH", "4"))
MAX_NAME_LEN = 64
MAX_REPORTED = 20


def policy_mode() -> str:
    mode = os.environ.get("TEMPLATE_POLICY", "enforce").strip().lower()
    return mode if mode in ("enforce", "audit", "off") else "enforce"


# Node classes that may appear. Anything else is a violation.
ALLOWED_NODES = (
    nodes.Template, nodes.Output, nodes.TemplateData,
    nodes.If, nodes.For,
    nodes.Name, nodes.Const, nodes.Getattr, nodes.Getitem, nodes.Slice, nodes.Tuple, nodes.List,
    nodes.And, nodes.Or, nodes.Not, nodes.Compare, nodes.Operand, nodes.Neg, nodes.Pos,
    nodes.Add, nodes.Sub, nodes.Div, nodes.FloorDiv, nodes.Mod, nodes.Concat, nodes.CondExpr,
    nodes.Filter, nodes.Test,
)


class TemplatePolicyError(TemplateError):
    """The template contains something that is not allowed. `violations` is a list of {"rule", "detail"} dicts."""

    def __init__(self, violations: List[Dict[str, str]], total: int):
        self.violations = violations
        self.total = total
        kinds = sorted({v["rule"] for v in violations})
        super().__init__(f"Template contains {total} construct(s) that are not allowed ({', '.join(kinds)})")


def _short(node: nodes.Node) -> str:
    """A short, safe description of a node for the error message (never the whole payload)."""
    try:
        if isinstance(node, nodes.Name):
            return node.name[:MAX_NAME_LEN]
        if isinstance(node, nodes.Getattr):
            return f"{_short(node.node)}.{node.attr}"[:80]
        if isinstance(node, nodes.Call):
            return f"call of {_short(node.node)}"[:80]
        if isinstance(node, (nodes.Filter, nodes.Test)):
            return str(node.name)[:MAX_NAME_LEN]
        if isinstance(node, nodes.Const):
            return repr(node.value)[:40]
    except Exception:
        pass
    return type(node).__name__


def check_template_tree(tree: nodes.Template) -> Tuple[List[Dict[str, str]], int]:
    """Return (the first violations of `tree`, the total number). Empty list = acceptable. Iterative, so a deeply nested payload cannot exhaust the stack."""
    violations: List[Dict[str, str]] = []
    total = 0
    count = 0

    def add(rule: str, node: nodes.Node, extra: str = "") -> None:
        nonlocal total
        total += 1
        if len(violations) < MAX_REPORTED:
            violations.append({"rule": rule, "detail": (_short(node) + (f" ({extra})" if extra else ""))[:120]})

    stack: List[Any] = [(tree, 1, 0)]  # node, depth, loop depth
    while stack:
        node, depth, loops = stack.pop()
        count += 1
        if count > MAX_NODES:
            add("too-large", node, f"more than {MAX_NODES} elements")
            break
        if depth > MAX_DEPTH:
            add("too-deep", node, f"nesting deeper than {MAX_DEPTH}")
            continue
        if not isinstance(node, ALLOWED_NODES):
            add("not-allowed", node, type(node).__name__)
            continue  # do not look inside: it is refused as a whole

        if isinstance(node, nodes.Name):
            if node.name.startswith("_") or node.name in FORBIDDEN_NAMES or len(node.name) > MAX_NAME_LEN:
                add("forbidden-name", node)
        elif isinstance(node, nodes.Getattr):
            if node.attr.startswith("_") or len(node.attr) > MAX_NAME_LEN:
                add("forbidden-attribute", node)
        elif isinstance(node, nodes.Getitem):
            arg = node.arg
            if isinstance(arg, nodes.Const) and isinstance(arg.value, str) and (arg.value.startswith("_") or len(arg.value) > MAX_NAME_LEN):
                add("forbidden-attribute", node, f"[{arg.value[:30]!r}]")
        elif isinstance(node, nodes.Filter):
            if node.name not in ALLOWED_FILTERS:
                add("filter-not-allowed", node)
            if getattr(node, "dyn_args", None) or getattr(node, "dyn_kwargs", None):
                add("not-allowed", node, "dynamic filter arguments")
        elif isinstance(node, nodes.Test):
            if node.name not in ALLOWED_TESTS:
                add("test-not-allowed", node)
            if getattr(node, "dyn_args", None) or getattr(node, "dyn_kwargs", None):
                add("not-allowed", node, "dynamic test arguments")
        elif isinstance(node, nodes.For):
            if node.recursive:
                add("not-allowed", node, "recursive loop")
            loops += 1
            if loops > MAX_LOOP_DEPTH:
                add("too-deep", node, f"loops nested deeper than {MAX_LOOP_DEPTH}")
        elif isinstance(node, nodes.Const):
            if isinstance(node.value, str) and len(node.value) > 10000:
                add("too-large", node, "very long constant")

        # Children. Statement bodies (For/If) do not nest expression depth, but loops count for the loop limit.
        for child in node.iter_child_nodes():
            stack.append((child, depth + 1, loops))
    if total > len(violations):
        violations.append({"rule": "more", "detail": f"{total - len(violations)} more violation(s) not listed"})
    return violations, total


def enforce(tree: nodes.Template, source_name: str | None = None) -> None:
    """Raise TemplatePolicyError if the tree violates the policy (mode enforce); log only in mode audit."""
    mode = policy_mode()
    if mode == "off":
        return
    violations, total = check_template_tree(tree)
    if not violations:
        return
    err = TemplatePolicyError(violations, total=total)
    if mode == "audit":
        logger.warning("template policy (audit, not blocking): %s | %s", err, violations[:5])
        return
    logger.warning("template refused by the policy: %s | %s", err, violations[:5])
    raise err


class PolicyEnvironment(ImmutableSandboxedEnvironment):
    """The immutable sandbox plus the template policy. No Jinja globals (cycler, joiner, namespace, lipsum, range, dict)."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.globals.clear()

    def _parse(self, source: str, name: str | None, filename: str | None) -> nodes.Template:  # type: ignore[override]
        tree = super()._parse(source, name, filename)
        enforce(tree, name)
        return tree
