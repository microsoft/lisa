# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

"""Trace in-file Tool implementations, consumers and guarded call sites."""

import ast
from dataclasses import dataclass, field
from typing import Dict, Iterator, List, Set, Tuple


@dataclass
class ToolImpact:
    tools: Set[str] = field(default_factory=set)
    factory_guards: List[ast.expr] = field(default_factory=list)
    guarded_calls: List[Tuple[str, ast.expr, str]] = field(default_factory=list)


def _name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def _retrieved_tool(node: ast.AST) -> str:
    if (
        isinstance(node, ast.Subscript)
        and isinstance(node.value, ast.Attribute)
        and node.value.attr == "tools"
    ):
        return _name(node.slice)
    return ""


def _statement_sequences(
    node: ast.AST, parents: Dict[ast.AST, ast.AST]
) -> Iterator[Tuple[List[ast.stmt], int]]:
    current = node
    while current in parents:
        parent = parents[current]
        for field_name in ("body", "orelse", "finalbody"):
            statements = getattr(parent, field_name, None)
            if isinstance(statements, list) and current in statements:
                yield statements, statements.index(current)
                break
        current = parent


def _contains_control_exit(node: ast.AST, root: bool = True) -> bool:
    if isinstance(node, (ast.Return, ast.Raise, ast.Break, ast.Continue)):
        return True
    if not root and isinstance(
        node,
        (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef),
    ):
        return False
    return any(
        _contains_control_exit(child, root=False)
        for child in ast.iter_child_nodes(node)
    )


def _block_always_exits(statements: List[ast.stmt]) -> bool:
    return any(
        isinstance(statement, (ast.Return, ast.Raise, ast.Break, ast.Continue))
        or (
            isinstance(statement, ast.If)
            and bool(statement.orelse)
            and _block_always_exits(statement.body)
            and _block_always_exits(statement.orelse)
        )
        for statement in statements
    )


def _preceding_exit_guards(
    node: ast.AST, parents: Dict[ast.AST, ast.AST]
) -> Iterator[ast.expr]:
    for statements, index in _statement_sequences(node, parents):
        for statement in statements[:index]:
            if not isinstance(statement, ast.If) or not _contains_control_exit(
                statement
            ):
                continue
            body_exits = _block_always_exits(statement.body)
            else_exits = bool(statement.orelse) and _block_always_exits(
                statement.orelse
            )
            if body_exits and not else_exits:
                yield ast.UnaryOp(op=ast.Not(), operand=statement.test)
            elif else_exits and not body_exits:
                yield statement.test
            else:
                yield ast.Name(id="UNRESOLVED_REACHABILITY", ctx=ast.Load())


def _declared_tool_dependencies(owner: ast.ClassDef) -> Set[str]:
    """Return Tool class names declared by a Tool's dependencies property."""
    dependencies: Set[str] = set()
    for method in owner.body:
        if not isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if method.name != "dependencies":
            continue
        for node in ast.walk(method):
            if not isinstance(node, ast.Return) or node.value is None:
                continue
            if not isinstance(node.value, (ast.List, ast.Tuple, ast.Set)):
                continue
            dependencies.update(
                _name(item)
                for item in node.value.elts
                if isinstance(item, (ast.Name, ast.Attribute))
            )
    return dependencies


def _guards(node: ast.AST, parents: Dict[ast.AST, ast.AST]) -> Iterator[ast.expr]:
    target = node
    while node in parents:
        parent = parents[node]
        if isinstance(parent, ast.If):
            if node in parent.body:
                yield parent.test
            elif node in parent.orelse:
                yield ast.UnaryOp(op=ast.Not(), operand=parent.test)
        elif isinstance(parent, ast.BoolOp) and node in parent.values:
            index = parent.values.index(node)
            for operand in parent.values[:index]:
                if isinstance(parent.op, ast.And):
                    yield operand
                else:
                    yield ast.UnaryOp(op=ast.Not(), operand=operand)
        node = parent
    yield from _preceding_exit_guards(target, parents)


def _implementation_guards(
    classes: Dict[str, ast.ClassDef],
    changed: Set[str],
    parents: Dict[ast.AST, ast.AST],
) -> List[ast.expr]:
    guards: List[ast.expr] = []
    for owner in classes.values():
        for method in owner.body:
            if not isinstance(method, ast.FunctionDef) or method.name != "create":
                continue
            for node in ast.walk(method):
                value = (
                    node.value
                    if isinstance(node, (ast.Assign, ast.AnnAssign, ast.Return))
                    else None
                )
                if value is not None and (
                    _name(value) in changed
                    or isinstance(value, ast.Call)
                    and _name(value.func) in changed
                ):
                    guards.extend(_guards(node, parents))
    return guards


def _enclosing_function(node: ast.AST, parents: Dict[ast.AST, ast.AST]) -> ast.AST:
    parent = parents.get(node)
    while parent is not None:
        if isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return parent
        parent = parents.get(parent)
    return node


def _tool_aliases(method: ast.FunctionDef) -> Dict[str, str]:
    aliases: Dict[str, str] = {}
    for node in ast.walk(method):
        if not isinstance(node, (ast.Assign, ast.AnnAssign)):
            continue
        tool = _retrieved_tool(node.value) if node.value is not None else ""
        if tool:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            aliases.update({ast.unparse(target): tool for target in targets})
    return aliases


def _helper_context_source(
    guards: List[ast.expr],
    chain: List[ast.FunctionDef],
    helpers: Dict[str, ast.FunctionDef],
) -> str:
    context_methods = list(chain[1:])
    for guard in guards:
        for call in ast.walk(guard):
            if (
                isinstance(call, ast.Call)
                and isinstance(call.func, ast.Attribute)
                and isinstance(call.func.value, ast.Name)
                and call.func.value.id == "self"
                and call.func.attr in helpers
            ):
                helper = helpers[call.func.attr]
                if helper not in context_methods:
                    context_methods.append(helper)
    return "\n\n".join(ast.unparse(helper) for helper in context_methods)


def _trace_guarded_calls(
    owner: ast.ClassDef,
    method: ast.FunctionDef,
    helpers: Dict[str, ast.FunctionDef],
    methods: Dict[str, Set[str]],
    parents: Dict[ast.AST, ast.AST],
    chain: List[ast.FunctionDef],
    inherited_guards: List[ast.expr],
    active: Set[ast.FunctionDef],
    result: List[Tuple[str, ast.expr, str]],
) -> None:
    if method in active:
        return
    active.add(method)
    aliases = _tool_aliases(method)
    for node in ast.walk(method):
        if (
            not isinstance(node, ast.Call)
            or not isinstance(node.func, ast.Attribute)
            or _enclosing_function(node, parents) is not method
        ):
            continue
        receiver = node.func.value
        tool = (
            owner.name
            if isinstance(receiver, ast.Name) and receiver.id == "self"
            else _retrieved_tool(receiver) or aliases.get(ast.unparse(receiver), "")
        )
        guards = list(dict.fromkeys(inherited_guards + list(_guards(node, parents))))
        if tool in methods.get(node.func.attr, set()):
            helper_source = _helper_context_source(guards, chain, helpers)
            caller = " -> ".join(f"{owner.name}.{item.name}" for item in chain)
            result.extend((caller, guard, helper_source) for guard in guards)
        if (
            isinstance(receiver, ast.Name)
            and receiver.id == "self"
            and node.func.attr in helpers
        ):
            _trace_guarded_calls(
                owner,
                helpers[node.func.attr],
                helpers,
                methods,
                parents,
                chain + [helpers[node.func.attr]],
                guards,
                active,
                result,
            )
    active.remove(method)


def _guarded_calls(
    owner: ast.ClassDef,
    methods: Dict[str, Set[str]],
    parents: Dict[ast.AST, ast.AST],
) -> List[Tuple[str, ast.expr, str]]:
    result: List[Tuple[str, ast.expr, str]] = []
    helpers = {
        node.name: node for node in owner.body if isinstance(node, ast.FunctionDef)
    }
    for method in helpers.values():
        _trace_guarded_calls(
            owner, method, helpers, methods, parents, [method], [], set(), result
        )
    return result


def tool_change_impact(source: ast.Module, lines: Set[int]) -> ToolImpact:
    classes = {
        node.name: node for node in source.body if isinstance(node, ast.ClassDef)
    }
    bases = {
        name: {_name(base) for base in owner.bases} for name, owner in classes.items()
    }
    tool_classes = {"Tool"}
    while True:
        derived = {name for name in classes if bases[name] & tool_classes}
        if derived <= tool_classes:
            break
        tool_classes.update(derived)
    changed = {
        name
        for name, owner in classes.items()
        if name in tool_classes
        and any(
            owner.lineno <= line <= (owner.end_lineno or owner.lineno) for line in lines
        )
    }
    if not changed:
        return ToolImpact()

    impacted = set(changed)
    while True:
        ancestors = set().union(*(bases.get(name, set()) for name in impacted))
        consumers = {
            name
            for name, owner in classes.items()
            if name in tool_classes
            and (
                any(_retrieved_tool(node) in impacted for node in ast.walk(owner))
                or bool(_declared_tool_dependencies(owner) & impacted)
            )
        }
        added = (ancestors | consumers) & classes.keys()
        if added <= impacted:
            break
        impacted.update(added)

    parents = {
        child: node for node in ast.walk(source) for child in ast.iter_child_nodes(node)
    }
    methods: Dict[str, Set[str]] = {}
    for name in changed:
        ancestors = {name}
        while True:
            added = set().union(*(bases.get(item, set()) for item in ancestors))
            if added <= ancestors:
                break
            ancestors.update(added)
        for method in classes[name].body:
            if isinstance(method, ast.FunctionDef) and any(
                method.lineno <= line <= (method.end_lineno or method.lineno)
                for line in lines
            ):
                methods.setdefault(method.name, set()).update(ancestors)

    return ToolImpact(
        tools=impacted,
        factory_guards=_implementation_guards(classes, changed, parents),
        guarded_calls=[
            call
            for name, owner in classes.items()
            if name in tool_classes
            for call in _guarded_calls(owner, methods, parents)
        ],
    )
