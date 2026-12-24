"""Map a fw-hdl component class's processes to process-block IR ("Z8").

The blocks of a class (spec ``semantics/processes.md``, "Process kinds"):

- ``step()`` of a class implementing ``fw_step_if`` and each
  `` `fw_step(name) `` block: a ``ProcKind.STEP`` block;
- ``comb()`` of a class implementing ``fw_comb_if`` and each
  `` `fw_comb(name) `` block: a ``ProcKind.COMB`` block;
- ``reset_state()`` (``fw_reset_state_if``) is split over the step blocks
  by what each of its statements writes (``reset_body``);
- ``run()`` of a class implementing ``fw_run_if`` (with the component
  functions and tasks it calls): a ``ProcKind.TASK`` block with the
  signals it ``reads`` and ``writes`` (``read()``/``write()``; component
  fields are not listed) and the API methods it calls through ports
  (``port_calls``), checked by zuspec-synth's ``check_task_signal``
  (``FW-E-TASK-SIGNAL``: task code touches no signal). Each other task of a user class that calls a
  task-to-sync crossing's method (an export's ``access()``, say), or that
  touches a signal and is not reached from ``run()``, is a
  ``ProcKind.TASK`` block too, named for the task. A task block's
  ``body`` and ``args`` are the task's code (ProcBlock): blocking calls
  in ``ExprAwait``, and ``i = p.get_if(); i.m(...)`` on API port ``p`` as
  ``p.m(...)`` on the endpoint (``ExprHierarchical([p])``), ``i`` dropped.
  Code it cannot map leaves the body empty, with ``FW-W-TASK-MAP``.
- each method of an API the class implements (a task or a function) that
  touches a signal or calls through a port: an ``ApiImpl`` in
  :attr:`ProcMapper.api_impls` (the caller sets ``api_impls``), task code
  when a call from task code through a port reaches it.

A call of a crossing's method (``fw_to_sync``/``fw_from_sync``/``fw_sync_notify``, on a path
from the component) is recorded in the block's ``xing_uses``, for
zuspec-synth's ``check_sync_xing``; in a step or comb body it is
``ExprCall(ExprAttribute(<crossing field>, method), args)`` (an output
argument as its target), which zuspec-synth's crossing lowering rewrites.

In a body, ``s.write(v)`` is an assignment to ``s`` and ``s.read()`` is
``s`` itself: a step block's assignments are registers, a comb block's
wires. An assignment to a component field is a write of that field: plain
(``StmtAssign``), compound or an increment/decrement statement (``t op= v``,
``t++``, ``--t``: ``StmtAugAssign``); each counts as a write for the
checks below.
``fw_domain #(fw_reset_kind)::in_reset(x)`` is ``ExprInReset`` on the reset
domain of ``x``. ``ProcBlock.writes`` lists the paths each block writes,
including the writes of the component functions it calls.

Checks ("Register or wire", "Lowering"), reported with the code first in
the message:

- a write whose target is not a path from the component (a signal handle
  in a local, say): ``FW-E-WRITE-PATH``;
- a path written by two step or comb blocks: ``FW-E-WRITE-MULTI`` (task
  code writes no signal: ``check_task_signal``);
- with ``emit=True`` (a back end lowering the class to RTL): a class
  implementing ``fw_run_if`` whose ``run()`` does more than hand off
  (it writes or reads component state or pins, or uses time; crossing
  methods and API-port calls are hand-off) is ``FW-E-EMIT-RUN``; ``fw_time`` or a
  waiting domain operation in a block, or a function it calls, is
  ``FW-E-EMIT-TIME``. With ``lower_run`` as well, ``run()`` is lowered
  (fw-hdl run-lowering-plan.md): its task block has ``lower`` set, and
  only what is outside the lowered subset is ``FW-E-EMIT-RUN``, naming the
  construct (``_run_subset``; code that does not map is an error here, not
  ``FW-W-TASK-MAP``). ``tick(this[, n])`` is legal in it.

Clock and reset domains are not set here: they come from the domains the
written interfaces resolve to, which the caller knows.
"""
from typing import Dict, List, Optional, Tuple

import pyslang

from zuspec.ir.core.domain import DomainRef
from zuspec.ir.core.expr import (ExprAttribute, ExprAwait, ExprCall, ExprCast, ExprConcat, ExprConstant, ExprHierarchical,
                                 ExprHierarchicalElem)
from zuspec.ir.core.fields import SignalDirection
from zuspec.ir.core.data_type import DataTypeInt, Function
from zuspec.ir.core.proc_block import (ApiImpl, ExprInReset, PortCall, ProcBlock, ProcConst,
                                       ProcKind, SharedObject, SyncXingUse)
from zuspec.ir.core.stmt import Arg, Arguments, StmtAssign
from zuspec.fe.sv.config import SVToZuspecConfig
from zuspec.fe.sv.error import ErrorReporter
from zuspec.fe.sv.expr_mapper import ExprMapper
from zuspec.fe.sv.stmt_mapper import StmtMapper, is_incdec

_EK = pyslang.ast.ExpressionKind
_SK = pyslang.ast.SymbolKind

STEP_IF = "fw_step_if"
COMB_IF = "fw_comb_if"
RESET_STATE_IF = "fw_reset_state_if"
RUN_IF = "fw_run_if"

_MACRO = {"__fw_step_": ProcKind.STEP, "__fw_comb_": ProcKind.COMB}
_DOMAIN_WAIT = ("tick", "wait_reset_done", "wait_assert")
_XING = ("fw_to_sync", "fw_from_sync", "fw_from_sync_held", "fw_sync_notify")
_EP = ("fw_port", "fw_export", "fw_socket")
_DIR = {pyslang.ast.ArgumentDirection.In: SignalDirection.INPUT,
        pyslang.ast.ArgumentDirection.Out: SignalDirection.OUTPUT,
        pyslang.ast.ArgumentDirection.InOut: SignalDirection.INOUT}


def _pkg_func(sub) -> bool:
    """True if *sub* is a function declared in a package (not a class
    method), outside fw_hdl_pkg."""
    if sub is None or getattr(sub, "subroutineKind", None) != pyslang.ast.SubroutineKind.Function:
        return False
    parts = str(getattr(sub, "hierarchicalPath", "")).split("::")
    return len(parts) == 2 and parts[0] != "fw_hdl_pkg" \
        and sub.compilation.getPackage(parts[0]) is not None


def _is_task(sub) -> bool:
    return getattr(sub, "subroutineKind", None) == pyslang.ast.SubroutineKind.Task


def _get_if(e) -> Optional[List[str]]:
    """The path of API endpoint ``p`` if *e* is ``p.get_if()``, else None."""
    if e is None or e.kind != _EK.Call or getattr(e.subroutine, "name", "") != "get_if" \
            or _owner(e.subroutine) not in _EP:
        return None
    tc = getattr(e, "thisClass", None)
    return _path(tc) if tc is not None else None


def _receiver(e) -> Optional[str]:
    """The receiver named in a method call's syntax (``desc`` of
    ``desc.get(d)``), or None. Calls on an interface port carry no
    ``thisClass``; the port is only in the syntax."""
    left = getattr(getattr(e, "syntax", None), "left", None)
    rcv = getattr(left, "left", None)
    if rcv is None:
        return None
    # The identifier token's text: str(rcv) carries leading trivia (a
    # comment on the line before the call).
    tok = getattr(rcv, "identifier", None)
    s = tok.valueText if tok is not None else str(rcv).strip()
    return s if s.isidentifier() else None


def _shared(sym):
    """The interface instance in which *sym* is declared, None if it is not
    in one, or in a channel (an ``rv_if``)."""
    body = getattr(getattr(sym, "parentScope", None), "containingInstance", None)
    d = getattr(body, "definition", None)
    if d is None or d.definitionKind != pyslang.ast.DefinitionKind.Interface or d.name == "rv_if":
        return None
    return body.parentInstance


def _api_local(sym) -> bool:
    """True if *sym* is a local of an interface-class (API) type."""
    t = getattr(sym, "type", None)
    t = getattr(t, "canonicalType", t)
    return sym.kind == _SK.Variable and bool(getattr(t, "isInterface", False))


def _api_class(sub) -> str:
    """``pkg::cls`` of the API class that declares *sub* (parameters
    dropped), or its class name alone outside a package."""
    hp, out, depth = str(getattr(sub, "hierarchicalPath", "")), [], 0
    for ch in hp:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif depth == 0:
            out.append(ch)
    parts = [x.split("#")[0] for x in "".join(out).split("::")]
    return "::".join(parts[:-1])


def _base(cls):
    b = cls.baseClass
    return b.canonicalType if b is not None and b.canonicalType.isClass else None


def implemented(cls) -> List[str]:
    """The interface classes *cls* and its bases implement, by name."""
    names = []
    c = cls
    while c is not None:
        for i in c.implementedInterfaces:
            g = getattr(i, "genericClass", None)
            n = g.name if g is not None else i.name
            if n not in names:
                names.append(n)
        c = _base(c)
    return names


def field_index(cls) -> Dict[str, int]:
    """Class properties of *cls* and its bases (base first), name -> index;
    the macros' block instances are left out."""
    chain = []
    c = cls
    while c is not None:
        chain.insert(0, c)
        c = _base(c)
    idx: Dict[str, int] = {}
    for c in chain:
        for m in c:
            if m.kind == _SK.ClassProperty and not m.name.startswith("__fw") \
                    and m.name not in idx:
                idx[m.name] = len(idx)
    return idx


def _path(e) -> Optional[List[str]]:
    """The component path *e* names (``[]`` for ``this``), or None."""
    k = e.kind
    if k == _EK.NamedValue:
        if e.symbol.kind == _SK.ClassProperty:
            return [e.symbol.name]
        return [] if e.symbol.name == "this" else None
    if k == _EK.MemberAccess:
        base = _path(e.value)
        return None if base is None else base + [e.member.name]
    if k == _EK.Conversion:
        return _path(e.operand)
    return None


def _target_path(e) -> Optional[List[str]]:
    """The path an assignment to *e* writes: a select writes its whole base."""
    while e.kind in (_EK.ElementSelect, _EK.RangeSelect, _EK.Conversion):
        e = e.value if e.kind != _EK.Conversion else e.operand
    return _path(e)


def _owner(sub) -> str:
    """The class a subroutine is declared in, by name without parameters
    (which may themselves hold ``::``: ``fw_to_sync#(p::c::req_t)::take``)."""
    hp, out, depth = str(getattr(sub, "hierarchicalPath", "")), [], 0
    for ch in hp:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif depth == 0:
            out.append(ch)
    parts = "".join(out).split("::")
    return parts[-2].split("#")[0] if len(parts) > 1 else ""


def _local_root(e) -> bool:
    """True if *e* is a member or element of a block's local variable."""
    while e.kind in (_EK.MemberAccess, _EK.ElementSelect, _EK.RangeSelect, _EK.Conversion):
        e = e.value if e.kind != _EK.Conversion else e.operand
    return e.kind == _EK.NamedValue and e.symbol.kind == _SK.Variable


def _chain(cls) -> List[str]:
    names = []
    c = cls
    while c is not None:
        names.append(c.name)
        c = _base(c)
    return names


class _Scan:
    """What a function body does, with the component functions it calls:
    the paths it writes and reads, unattributable writes, time operations."""

    def __init__(self, cls):
        self.cls = cls
        self.chain = _chain(cls)
        self.writes: List[List[str]] = []
        self.reads: List[List[str]] = []
        self.sig_writes: List[List[str]] = []   # signals only (write()), not fields
        self.sig_reads: List[List[str]] = []    # read(); a select's whole base
        self.bad: List[str] = []
        self.time: List[str] = []
        self.time_calls: List[tuple] = []    # (owner, name, call), as time
        self.xing: List[tuple] = []          # (path, method), first use first
        self.port_calls: List[tuple] = []    # (endpoint path, method), first first
        self.port_api: Dict[tuple, str] = {}  # (endpoint path, method) -> API class
        self._alias: Dict[str, List[str]] = {}   # API local -> its endpoint
        self._seen: List[str] = []

    def _w(self, p):
        if p not in self.writes:
            self.writes.append(list(p))

    def sub(self, sub) -> "_Scan":
        if sub is None or sub.body is None or sub.name in self._seen:
            return self
        self._seen.append(sub.name)
        calls = []

        def v(n):
            k = getattr(n, "kind", None)
            if k == pyslang.ast.StatementKind.VariableDeclaration:
                # the visitor does not enter a local's initializer
                init = getattr(n.symbol, "initializer", None)
                if init is not None:
                    ep = _get_if(init)
                    if ep is not None and _api_local(n.symbol):
                        self._alias[n.symbol.name] = ep
                    init.visit(v)
            elif k == _EK.Assignment or is_incdec(n):
                # t = v, t op= v, t++, ++t, t--, --t: all write t
                left = n.left if k == _EK.Assignment else n.operand
                if k == _EK.Assignment and left.kind == _EK.NamedValue \
                        and _api_local(left.symbol):
                    ep = _get_if(n.right)
                    if ep is not None:
                        self._alias[left.symbol.name] = ep
                p = _target_path(left)
                if p is not None:
                    self._w(p)
                elif left.kind == _EK.MemberAccess and not _local_root(left):
                    self.bad.append(str(left.syntax).strip())
            elif k == _EK.Call:
                s = n.subroutine
                name = getattr(s, "name", "")
                owner = _owner(s)
                tc = getattr(n, "thisClass", None)
                ep = None
                if tc is not None and name != "get_if":
                    ep = _get_if(tc)
                    if ep is None and tc.kind == _EK.NamedValue:
                        ep = self._alias.get(tc.symbol.name)
                if ep is not None:
                    if (ep, name) not in self.port_calls:
                        self.port_calls.append((ep, name))
                        self.port_api[(tuple(ep), name)] = _api_class(s)
                elif owner in _XING and tc is not None:
                    p = _path(tc)
                    if p is not None and (p, name) not in self.xing:
                        self.xing.append((p, name))
                elif name == "write" and tc is not None and owner.startswith("fw_"):
                    p = _path(tc)
                    if p is not None:
                        self._w(p)
                    else:
                        self.bad.append(str(n.syntax).strip())
                    sp = _target_path(tc)
                    if sp is not None and sp not in self.sig_writes:
                        self.sig_writes.append(sp)
                elif name == "read" and tc is not None and owner.startswith("fw_"):
                    p = _path(tc)
                    if p is not None and p not in self.reads:
                        self.reads.append(p)
                    sp = _target_path(tc)
                    if sp is not None and sp not in self.sig_reads:
                        self.sig_reads.append(sp)
                elif owner == "fw_time" or (owner == "fw_domain" and name in _DOMAIN_WAIT):
                    self.time.append(str(n.syntax).strip())
                    self.time_calls.append((owner, name, n))
                elif tc is None and owner in self.chain:
                    calls.append(name)

        sub.body.visit(v)
        for name in calls:
            f = self.cls.find(name)
            if f is not None and f.kind == _SK.Subroutine:
                self.sub(f)
        return self


def _run_subset(sc: _Scan) -> List[str]:
    """What a ``run()`` to lower uses outside the lowered subset, by
    construct (run-lowering-plan.md P0): a domain operation other than
    ``tick(this[, n])`` and ``wait_reset_done(this)``, ``fw_time``, a write
    that is not a path. The rest (D1: no field a step or comb block writes;
    the statements and expressions) zuspec-synth's run lowering checks on
    the IR. A call through an API port is in the subset here: std's
    ``fw_get_if::get`` and ``fw_put_if::put`` lower to ready/valid pins
    (P5), and a call through a port bound to another component's export is
    inlined by zuspec-synth (P6), which sees the bindings this class does
    not; zuspec-synth names a call it cannot lower."""
    out = []
    for owner, name, call in sc.time_calls:
        args = list(call.arguments)
        a0 = args[0] if args else None
        while a0 is not None and a0.kind == _EK.Conversion:
            a0 = a0.operand
        this = a0 is not None and str(getattr(a0, "syntax", "") or "").strip() == "this"
        if owner == "fw_domain" and name in ("tick", "wait_reset_done") and this:
            continue
        out.append(f"'{str(call.syntax).strip()}'")
    for b in sc.bad:
        out.append(f"'{b}' (a write of a target that is not a path)")
    return out


def _uses(sc: _Scan) -> List[SyncXingUse]:
    return [SyncXingUse(path=list(p), method=m) for p, m in sc.xing]


def _calls(sc: _Scan) -> List[PortCall]:
    return [PortCall(path=list(p), method=m) for p, m in sc.port_calls]


def _api_methods(cls) -> List[str]:
    """The methods of the APIs (interface classes outside fw_hdl_pkg, with
    the ones they extend) that class *cls* and its bases implement."""
    out: List[str] = []
    seen = set()

    def walk(i):
        g = getattr(i, "genericClass", None)
        key = str(getattr(i, "hierarchicalPath", "")) or i.name
        if key in seen:
            return
        seen.add(key)
        if key.startswith("fw_hdl_pkg::") or (g is not None and str(
                getattr(g, "hierarchicalPath", "")).startswith("fw_hdl_pkg::")):
            return
        for m in i:
            if m.kind == _SK.MethodPrototype and m.name not in out:
                out.append(m.name)
        for b in getattr(i, "implementedInterfaces", None) or []:
            walk(b.canonicalType if hasattr(b, "canonicalType") else b)
    c = cls
    while c is not None:
        for i in c.implementedInterfaces:
            walk(i.canonicalType if hasattr(i, "canonicalType") else i)
        c = _base(c)
    return out


def _find_sub(cls, name):
    """Subroutine *name* of class *cls* or its nearest base declaring it."""
    c = cls
    while c is not None:
        for m in c:
            if m.kind == _SK.Subroutine and m.name == name:
                return m
        c = _base(c)
    return None


def _user_tasks(cls) -> list:
    """The tasks of class *cls* and its bases outside fw_hdl_pkg, most
    derived first, one per name."""
    out, names = [], set()
    c = cls
    while c is not None:
        for m in c:
            if m.kind == _SK.Subroutine and m.subroutineKind == pyslang.ast.SubroutineKind.Task \
                    and m.name not in names \
                    and not str(getattr(m, "hierarchicalPath", "")).startswith("fw_hdl_pkg::"):
                names.add(m.name)
                out.append(m)
        c = _base(c)
    return out


_BITWISE = (pyslang.ast.BinaryOperator.BinaryAnd, pyslang.ast.BinaryOperator.BinaryOr,
            pyslang.ast.BinaryOperator.BinaryXor)
#: What has its own width and sign wherever it stands.
_FIXED = (_EK.NamedValue, _EK.HierarchicalValue, _EK.MemberAccess, _EK.ElementSelect,
          _EK.RangeSelect, _EK.Concatenation, _EK.Replication, _EK.Call)
_ONE_BIT = (_EK.BinaryOp, _EK.UnaryOp, _EK.Inside)


def _as_wire(e, t) -> bool:
    """True if *e*, put in the place of a wire of type *t*, is the wire's
    value in any expression: it has the type's width and sign, and what is
    around it cannot widen what is computed in it."""
    k = e.kind
    if k == _EK.Conversion and e.conversionKind != pyslang.ast.ConversionKind.Explicit:
        return _as_wire(e.operand, t)
    if e.type.bitWidth != t.bitWidth or bool(e.type.isSigned) != bool(t.isSigned):
        return False
    c = t.canonicalType
    if (c.isStruct or c.isPackedUnion) and not c.isMatching(e.type.canonicalType):
        return False
    if k in _FIXED or k in (_EK.Conversion, _EK.StructuredAssignmentPattern):
        return True
    if k == _EK.IntegerLiteral:
        return True                 # its width and sign are in the constant
    if t.isSigned:
        return False                # an unsigned neighbour changes how it widens
    if k == _EK.ConditionalOp:
        return _as_wire(e.left, t) and _as_wire(e.right, t)
    if k == _EK.BinaryOp and e.op in _BITWISE:
        return _as_wire(e.left, t) and _as_wire(e.right, t)
    return k in _ONE_BIT and _is_truth(e)


def _is_truth(e) -> bool:
    """An operator whose result is one bit whatever its operands are."""
    if e.kind == _EK.Inside:
        return True
    B, U = pyslang.ast.BinaryOperator, pyslang.ast.UnaryOperator
    return e.op in (
        B.Equality, B.Inequality, B.CaseEquality, B.CaseInequality, B.GreaterThan,
        B.GreaterThanEqual, B.LessThan, B.LessThanEqual, B.WildcardEquality,
        B.WildcardInequality, B.LogicalAnd, B.LogicalOr, B.LogicalImplication,
        B.LogicalEquivalence) if e.kind == _EK.BinaryOp else e.op in (
        U.LogicalNot, U.BitwiseAnd, U.BitwiseOr, U.BitwiseXor, U.BitwiseNand,
        U.BitwiseNor, U.BitwiseXnor)


class _ProcExprMapper(ExprMapper):
    """``read()`` as the signal, ``in_reset`` as ``ExprInReset``; signal
    and field paths as attribute chains on the self field."""

    def __init__(self, config, reporter, owner: "ProcMapper"):
        super().__init__(config, reporter)
        self._owner = owner

    def _driver(self, t, drv):
        """The driver *drv* of a wire of type *t*, in the wire's place: a cast
        to *t* unless *drv* is the same value there without one."""
        e = self.map_expression(drv)
        if e is None or self.type_fn is None or not t.isIntegral or _as_wire(drv, t):
            return e
        c = t.canonicalType
        if c.isStruct or c.isPackedUnion or c.isEnum:
            tt = self.type_fn(t)
            if tt is None:
                self.error_reporter.error(f"a wire of type '{t}' whose value has another type")
                return None
        else:
            tt = DataTypeInt(bits=int(t.bitWidth), signed=bool(t.isSigned),
                             four_state=bool(t.isFourState))
        return ExprCast(target_type=tt, value=e)

    def _map_expression(self, sv_expr):
        o = self._owner
        if (o._ifports or o._objects is not None) and sv_expr is not None:
            k = getattr(sv_expr, "kind", None)
            if k == _EK.NamedValue and o._objects is not None \
                    and sv_expr.symbol.kind == pyslang.ast.SymbolKind.EnumValue:
                return self._object_value(sv_expr)      # a constant, by value as a parameter
            if k == _EK.NamedValue and o._subst:
                # G-form: an ``assign``ed variable or an initialized
                # ``wire`` is its driver, substituted at each use.
                drv = o._subst.get(str(sv_expr.symbol.hierarchicalPath))
                if isinstance(drv, list):       # one driver for each bit, the lowest first
                    vals = [self._driver(t, d) for t, d in reversed(drv)]
                    return None if None in vals else ExprConcat(values=vals)
                if drv is not None:
                    return self._driver(sv_expr.type, drv)
            elif k in (_EK.MemberAccess, _EK.ElementSelect, _EK.RangeSelect) \
                    and sv_expr.syntax is not None:
                prev, self._hv_syntax = getattr(self, "_hv_syntax", None), sv_expr.syntax
                try:
                    return super()._map_expression(sv_expr)
                finally:
                    self._hv_syntax = prev
            elif k == _EK.HierarchicalValue:
                # G-form channel state (``desc.has``, ``r.item``): a
                # call with no arguments on the port's endpoint.
                # A nested use (``r.item.data``) has no syntax of its own:
                # the receiver then comes from the enclosing select.
                syn = sv_expr.syntax if sv_expr.syntax is not None else getattr(self, "_hv_syntax", None)
                rcv = str(syn).strip(" (").split(".")[0].strip() if syn is not None else None
                if rcv is not None and o._ifelems:
                    rcv = self._elem(rcv.split("[")[0].strip(), sv_expr.symbol) or rcv
                name = sv_expr.symbol.name
                if rcv in o._ifports:
                    if name not in o._ifports[rcv]:
                        self.error_reporter.error(
                            f"'{sv_expr.syntax}': '{name}' is not usable on port '{rcv}' "
                            f"here (only {', '.join(sorted(o._ifports[rcv]))})")
                        return None
                    return ExprCall(func=ExprAttribute(value=ExprHierarchical(
                        elements=[ExprHierarchicalElem(name=rcv)]), attr=name), args=[])
                if _shared(sv_expr.symbol) is not None:
                    return self._object_value(sv_expr)
                if o._objects is not None:
                    self.error_reporter.error(
                        f"'{str(sv_expr.syntax or sv_expr.symbol.hierarchicalPath).strip()}': outside "
                        f"the module, and not in a shared object (an interface that is no channel)")
                    return None
        return super()._map_expression(sv_expr)

    def _elem(self, port, member):
        """The element of array port *port* whose interface has *member*: the
        index may be any constant expression, so slang's instance decides. The
        path of a signal has the modport in it, that of a function has not."""
        path = member.hierarchicalPath.rpartition(".")[0]
        elems = self._owner._ifelems
        return elems.get((port, path)) or elems.get((port, path.rpartition(".")[0]))

    def _object_value(self, sv_expr):
        """A member of a shared object (or an enum constant), read: a parameter or an enum constant
        is its value, a variable a call with no arguments."""
        sym = sv_expr.symbol
        if sym.kind in (pyslang.ast.SymbolKind.Parameter, pyslang.ast.SymbolKind.EnumValue):
            if not sym.type.isIntegral:
                self.error_reporter.error(f"'{sv_expr.syntax}': a parameter of type {sym.type}")
                return None
            return ExprConstant(value=int(sym.value.value), width=sym.type.bitWidth,
                                signed=bool(sym.type.isSigned))
        return self._object_call(sv_expr, sym, sv_expr.type, (), [])

    def _object_type(self, t):
        """The IR type of an argument or result: a packed struct by name, else
        an integer (a typedef's name in an interface does not say its width:
        that may depend on the instance's parameters)."""
        c = t.canonicalType
        if not c.isIntegral:
            return None
        if c.isStruct or c.isPackedUnion:
            return self.type_fn(t)
        return DataTypeInt(bits=int(t.bitWidth), signed=bool(t.isSigned))

    def _object_call(self, sv_expr, sym, ret, params, args):
        """The call of *sym*, a method or variable of a shared object, and its
        signature in the object's ``methods``."""
        inst = _shared(sym)
        o, name, path = self._owner, inst.name, str(inst.hierarchicalPath)
        obj = o._objects.setdefault(name, SharedObject(name=name, path=path,
                                                       api=inst.definition.name))
        if obj.path != path or name in o._ifports:
            self.error_reporter.error(f"'{sv_expr.syntax}': '{name}' is {path} here, and "
                                      f"{'a port' if name in o._ifports else obj.path} elsewhere "
                                      "in this module")
            return None
        if not any(m.name == sym.name for m in obj.methods):
            decl = []
            for a in params:
                dt = self._object_type(a.type)
                if dt is None:
                    self.error_reporter.error(f"'{obj.api}.{sym.name}': argument '{a.name}' has "
                                              f"the type {a.type}")
                    return None
                decl.append(Arg(arg=a.name, datatype=dt, direction=_DIR.get(a.direction)))
            dt = None
            if not ret.isVoid:
                dt = self._object_type(ret)
                if dt is None:
                    self.error_reporter.error(f"'{obj.api}.{sym.name}' has the type {ret}")
                    return None
            obj.methods.append(Function(name=sym.name, args=Arguments(args=decl), returns=dt,
                                        is_task=_is_task(sym)))
        call = ExprCall(func=ExprAttribute(value=ExprHierarchical(
            elements=[ExprHierarchicalElem(name=name)]), attr=sym.name), args=args)
        return ExprAwait(value=call) if _is_task(sym) else call

    def _args(self, sv_expr):
        args = []
        for a in sv_expr.arguments:
            if a.kind == _EK.Assignment:        # an output argument: its target
                a = a.left
                if self._owner._object_target(a):
                    return None
            m = self.map_expression(a)
            if m is None:
                return None
            args.append(m)
        return args

    def _map_call(self, sv_expr):
        sub = sv_expr.subroutine
        name = getattr(sub, "name", "")
        tc = getattr(sv_expr, "thisClass", None)
        o = self._owner
        if tc is None and _shared(sub) is not None and o._objects is not None:
            args = self._args(sv_expr)
            return None if args is None else \
                self._object_call(sv_expr, sub, sub.returnType, sub.arguments, args)
        if o._aliases is not None and tc is None and o._ifports:
            # A module's call on an interface port (``desc.get(d)``): the
            # receiver is the port named in the call's syntax
            # (module_mapper: an rv_if port is a std get/put endpoint).
            rcv = _receiver(sv_expr)
            if o._ifelems:
                rcv = self._elem(rcv, sub) or rcv
            if rcv in o._ifports:
                if name not in o._ifports[rcv]:
                    self.error_reporter.error(
                        f"'{sv_expr.syntax}': '{name}' is not a method of port '{rcv}' "
                        f"here (only {', '.join(sorted(o._ifports[rcv]))})")
                    return None
                args = self._args(sv_expr)
                if args is None:
                    return None
                call = ExprCall(func=ExprAttribute(value=ExprHierarchical(
                    elements=[ExprHierarchicalElem(name=rcv)]), attr=name), args=args)
                return ExprAwait(value=call) if _is_task(sub) else call
        if o._aliases is not None:
            # Task code: a call through an API port, on the endpoint.
            ep = None
            if tc is not None:
                ep = _get_if(tc)
                if ep is None and tc.kind == _EK.NamedValue:
                    ep = o._aliases.get(tc.symbol.name)
            if ep is not None:
                args = self._args(sv_expr)
                if args is None:
                    return None
                call = ExprCall(func=ExprAttribute(value=ExprHierarchical(
                    elements=[ExprHierarchicalElem(name=n) for n in ep]), attr=name), args=args)
                return ExprAwait(value=call) if _is_task(sub) else call
            if _get_if(sv_expr) is not None:
                self.error_reporter.error(
                    f"'{sv_expr.syntax}': a port's get_if() only as a local's "
                    f"value or a call's receiver")
                return None
        if name == "read" and tc is not None and _path(tc) is not None \
                and not sv_expr.arguments:
            return self.map_expression(tc)
        if name == "write" and tc is not None and _path(tc) is not None:
            # Only as a statement (ProcStmtMapper); elsewhere an error.
            self.error_reporter.error(
                f"'{sv_expr.syntax}': a signal write is a statement")
            return None
        if _owner(sub) in _XING and tc is not None and _path(tc) is not None:
            x = self.map_expression(tc)
            args = self._args(sv_expr)
            if x is None or args is None:
                return None
            call = ExprCall(func=ExprAttribute(value=x, attr=name), args=args)
            return ExprAwait(value=call) if _is_task(sub) else call
        if name == "in_reset":
            # e.g. fw_hdl_pkg::fw_domain#(fw_reset_kind)::in_reset
            owner = str(getattr(sub, "hierarchicalPath", "")).split("::")[-2:-1]
            if owner and owner[0].split("#")[0] == "fw_domain":
                args = list(sv_expr.arguments)
                tgt = _path(args[0]) if args else []
                if tgt is None:
                    self.error_reporter.error(
                        f"'{sv_expr.syntax}': in_reset of an object that is not "
                        f"the component or one of its interfaces")
                    return None
                return ExprInReset(reset=DomainRef(kind="fw_reset_kind", target=tgt))
        if _pkg_func(sub) or o._ifports and tc is None and _receiver(sv_expr) is None \
                and getattr(sub, "subroutineKind", None) == pyslang.ast.SubroutineKind.Function:
            # A package function, or a module's own: a call by name, the
            # function itself in the component's proc_funcs (ProcMapper.map).
            known = o._fsubs.setdefault(name, sub)
            if str(known.hierarchicalPath) != str(sub.hierarchicalPath):
                self.error_reporter.error(f"two functions with the name '{name}': "
                                          f"{known.hierarchicalPath}, {sub.hierarchicalPath}")
                return None
        return super()._map_call(sv_expr)


class _ProcStmtMapper(StmtMapper):
    """``s.write(v)`` as ``s = v``; records each written path."""

    def __init__(self, config, reporter, em, owner: "ProcMapper"):
        super().__init__(config, reporter, em)
        self._owner = owner

    def _map_expression_statement(self, sv_stmt):
        e = getattr(sv_stmt, "expr", None)
        if e is not None and e.kind == _EK.Call \
                and getattr(e.subroutine, "name", "") == "write":
            tc = getattr(e, "thisClass", None)
            p = _path(tc) if tc is not None else None
            if p is not None and len(e.arguments) == 1:
                tgt = self.expr_mapper.map_expression(tc)
                val = self.expr_mapper.map_expression(e.arguments[0])
                if tgt is None or val is None:
                    return None
                self._owner._wrote(p)
                return StmtAssign(targets=[tgt], value=val)
        return super()._map_expression_statement(sv_stmt)

    def _map_assignment(self, sv_expr):
        if self._owner._object_target(sv_expr.left):
            return None
        al = self._owner._aliases
        if al is not None and sv_expr.left.kind == _EK.NamedValue \
                and _api_local(sv_expr.left.symbol):
            ep = _get_if(sv_expr.right)
            if ep is None:
                self.error_reporter.error(
                    f"'{sv_expr.syntax}': an API local takes only a port's get_if()")
                return None
            al[sv_expr.left.symbol.name] = ep
            return None
        p = _path(sv_expr.left)
        if p is not None:
            self._owner._wrote(p)
        r = super()._map_assignment(sv_expr)
        if r is not None and self._owner._ifports and getattr(sv_expr, "isNonBlocking", False):
            # G-form: ``x <= v`` takes effect after the cycle's actions.
            r.pragmas["nonblocking"] = True
        return r

    def _map_incdec(self, sv_expr):
        if self._owner._object_target(sv_expr.operand):
            return None
        p = _path(sv_expr.operand)
        if p is not None:
            self._owner._wrote(p)
        return super()._map_incdec(sv_expr)

    def _map_var_decl(self, sv_stmt):
        al = self._owner._aliases
        sym = sv_stmt.symbol
        if al is not None and _api_local(sym):
            # i = p.get_if(): calls on i are calls on p.
            if sym.initializer is not None:
                ep = _get_if(sym.initializer)
                if ep is None:
                    self.error_reporter.error(
                        f"local '{sym.name}': an API local takes only a port's get_if()")
                    return None
                al[sym.name] = ep
            return None
        return super()._map_var_decl(sv_stmt)


class ProcMapper:
    """Maps the step/comb blocks and ``reset_state()`` of a class.

    :param fields: field name -> index of the component IR's fields (by
        default :func:`field_index` of the class)
    :param type_fn: maps the slang type of a block's local to an IR type
        (without it, a local is an error)
    """

    def __init__(self, config: Optional[SVToZuspecConfig] = None,
                 reporter: Optional[ErrorReporter] = None,
                 fields: Optional[Dict[str, int]] = None,
                 emit: bool = False, type_fn=None, lower_run: bool = False):
        self.emit = emit
        self.lower_run = lower_run
        self.config = config or SVToZuspecConfig()
        self.reporter = reporter or ErrorReporter()
        self._fields = fields
        self._em = _ProcExprMapper(self.config, self.reporter, self)
        self._sm = _ProcStmtMapper(self.config, self.reporter, self._em, self)
        self._sm.type_fn = type_fn
        self._em.type_fn = type_fn          # casts
        self._writes: List[List[str]] = []
        self._aliases: Optional[Dict[str, List[str]]] = None   # task code: API locals
        # A module's interface ports: name -> the methods callable on it
        # (set by module_mapper.ModuleMapper).
        self._ifports: Dict[str, frozenset] = {}
        # The elements of its array ports: (port, path of the interface
        # instance connected to an element) -> the element's name, ``i[0]``.
        self._ifelems: Dict[Tuple[str, str], str] = {}
        # G-form: hierarchical path of an assign-driven variable or an
        # initialized wire -> its slang driver expression, or a list of
        # (type, driver) for each bit (module_mapper).
        self._subst: Dict[str, object] = {}
        # The interface instances outside a module that its code names
        # (None: not a module, or it may use none).
        self._objects: Optional[Dict[str, SharedObject]] = None
        self.api_impls: List[ApiImpl] = []   # set by map()
        # The package functions and tables the blocks use (set by map()).
        self.funcs: List[Function] = []
        self.consts: List[ProcConst] = []
        self._fsubs: Dict[str, object] = {}
        self._params: Dict[str, object] = {}
        self._em.on_param = lambda sym: self._params.setdefault(sym.name, sym)

    def _object_target(self, e) -> bool:
        """Reports a write to a variable of a shared object *e*."""
        while e.kind in (_EK.MemberAccess, _EK.ElementSelect, _EK.RangeSelect):
            e = e.value
        if self._objects is None or e.kind != _EK.HierarchicalValue or _shared(e.symbol) is None:
            return False
        self._em.error_reporter.error(f"'{e.symbol.name}' of '{_shared(e.symbol).name}' is written: "
                                      "a module changes a shared object only through its methods")
        return True

    def _wrote(self, p: List[str]) -> None:
        if p not in self._writes:
            self._writes.append(list(p))

    def _body(self, sub):
        self._writes = []
        body = self._sm.map_statements(sub.body) if sub.body is not None else []
        return body, self._writes

    def _task(self, cls, sub, strict: bool = False):
        """The body and arguments of task *sub* (see the module); an empty
        body, with a warning, when its code does not map (``strict``: a
        ``run()`` to lower, an error ``FW-E-EMIT-RUN`` naming the construct)."""
        rep = ErrorReporter()
        saved = (self._em.error_reporter, self._sm.error_reporter, self._writes)
        self._em.error_reporter = self._sm.error_reporter = rep
        self._aliases, self._writes = {}, []
        try:
            body = self._sm.map_statements(sub.body) if sub.body is not None else []
            args = []
            for a in sub.arguments:
                dt = self._sm.type_fn(a.type) if self._sm.type_fn is not None else None
                if dt is None:
                    rep.error(f"argument '{a.name}': unsupported type {a.type}")
                args.append(Arg(arg=a.name, datatype=dt, direction=_DIR.get(a.direction)))
        except Exception as e:      # an unmapped construct: no body
            rep.error(str(e))
            body, args = [], []
        finally:
            self._em.error_reporter, self._sm.error_reporter, self._writes = saved
            self._aliases = None
        if rep.has_errors() and strict:
            self.reporter.error(
                f"FW-E-EMIT-RUN: {cls.name}.{sub.name}: {rep.errors[0].message}: "
                f"not lowered to RTL")
            return [], []
        if rep.has_errors():
            self.reporter.warning(
                f"FW-W-TASK-MAP: {cls.name}.{sub.name}: task code not mapped to IR "
                f"({rep.errors[0].message})")
            return [], []
        return body, args

    def map(self, cls) -> List[ProcBlock]:
        """The process blocks of class *cls* (a pyslang ``ClassType``)."""
        self._fsubs, self._params = {}, {}
        self._em.set_field_context(self._fields if self._fields is not None
                                   else field_index(cls))
        ifs = implemented(cls)
        blocks: List[ProcBlock] = []

        def add(name, kind, func):
            sub = cls.find(func)
            if sub is None or sub.kind != _SK.Subroutine:
                self.reporter.error(f"{cls.name}: no function '{func}' for block '{name}'")
                return
            body, writes = self._body(sub)
            sc = _Scan(cls).sub(sub)
            for p in sc.writes:
                if p not in writes:
                    writes.append(p)
            for b in sc.bad:
                self.reporter.error(
                    f"FW-E-WRITE-PATH: {cls.name}.{name}: '{b}' writes a target "
                    f"that is not a path from the component")
            if self.emit and sc.time:
                self.reporter.error(
                    f"FW-E-EMIT-TIME: {cls.name}: block '{name}' uses "
                    f"'{sc.time[0]}', which is not lowered to RTL")
            blocks.append(ProcBlock(name=name, kind=kind, func=func, body=body,
                                    writes=writes, xing_uses=_uses(sc)))

        if STEP_IF in ifs:
            add("step", ProcKind.STEP, "step")
        if COMB_IF in ifs:
            add("comb", ProcKind.COMB, "comb")
        c = cls
        while c is not None:
            for m in c:
                if m.kind != _SK.ClassProperty:
                    continue
                for pre, kind in _MACRO.items():
                    if m.name.startswith(pre) and m.name.endswith("_i"):
                        fn = m.name[len(pre):-2]
                        if not any(b.name == fn for b in blocks):
                            add(fn, kind, fn)
            c = _base(c)
        reached = set()                      # the tasks run()'s block covers
        if RUN_IF in ifs:
            run = cls.find("run")
            sc = _Scan(cls).sub(run if run is not None and run.kind == _SK.Subroutine
                                else None)
            # A run() that only hands off (crossing methods and the
            # component's API ports; no state, pins or time) is dropped
            # from the RTL like other task code: it is the bridge's.
            lower = self.emit and self.lower_run and run is not None \
                and run.kind == _SK.Subroutine
            if lower:
                for what in _run_subset(sc):
                    self.reporter.error(f"FW-E-EMIT-RUN: {cls.name}: run(): {what} is "
                                        f"not lowered to RTL")
            elif self.emit and (sc.writes or sc.reads or sc.time or sc.bad
                                or run is None or run.kind != _SK.Subroutine):
                self.reporter.error(
                    f"FW-E-EMIT-RUN: {cls.name}: implements fw_run_if; run() is "
                    f"not lowered to RTL")
            if run is not None and run.kind == _SK.Subroutine:
                body, args = self._task(cls, run, strict=lower)
                blocks.append(ProcBlock(name="run", kind=ProcKind.TASK, func="run",
                                        body=body, args=args,
                                        writes=sc.sig_writes, reads=sc.sig_reads,
                                        xing_uses=_uses(sc), port_calls=_calls(sc),
                                        lower=bool(lower)))
                reached = set(sc._seen)
        for t in _user_tasks(cls):
            if any(b.func == t.name for b in blocks):
                continue
            sc = _Scan(cls).sub(t)
            # A task that touches signals is task code too (an export's API
            # task, say): its own block, unless run()'s block covers it.
            if sc.xing or ((sc.sig_reads or sc.sig_writes) and t.name not in reached):
                body, args = self._task(cls, t)
                blocks.append(ProcBlock(name=t.name, kind=ProcKind.TASK, func=t.name,
                                        body=body, args=args,
                                        writes=sc.sig_writes, reads=sc.sig_reads,
                                        xing_uses=_uses(sc), port_calls=_calls(sc)))
        # The API methods the class implements, task or function: task code
        # when a call through a port reaches them from task code.
        self.api_impls = []
        for name in _api_methods(cls):
            sub = _find_sub(cls, name)
            if sub is None or sub.body is None:
                continue
            sc = _Scan(cls).sub(sub)
            if sc.sig_reads or sc.sig_writes or sc.port_calls:
                self.api_impls.append(ApiImpl(name=name, task=_is_task(sub),
                                              reads=sc.sig_reads, writes=sc.sig_writes,
                                              port_calls=_calls(sc)))
        self._write_multi(cls, blocks)
        if RESET_STATE_IF in ifs:
            self._reset_state(cls, blocks)
        self._pkg_funcs()
        return blocks

    def _pkg_funcs(self) -> None:
        """Maps the package functions the blocks call (``_fsubs``), and
        those they call, to ``self.funcs``; the tables any of them read
        (``_params``) to ``self.consts``."""
        self.funcs, done = [], set()
        saved = (self._writes, self._aliases)
        self._aliases = None
        while len(done) < len(self._fsubs):
            name, sub = next((n, f) for n, f in self._fsubs.items() if n not in done)
            done.add(name)
            self._writes = []
            body = self._sm.map_statements(sub.body) if sub.body is not None else []
            tf = self._sm.type_fn
            args = []
            for a in sub.arguments:
                dt = tf(a.type) if tf is not None else None
                if dt is None or a.direction != pyslang.ast.ArgumentDirection.In:
                    self.reporter.error(f"function {name}: argument '{a.name}': only "
                                        f"inputs of integral type")
                args.append(Arg(arg=a.name, datatype=dt, direction=_DIR.get(a.direction)))
            ret = tf(sub.returnType) if tf is not None else None
            if ret is None:
                self.reporter.error(f"function {name}: unsupported return type {sub.returnType}")
            self.funcs.append(Function(name=name, args=Arguments(args=args), body=body,
                                       returns=ret))
            if self._em.locs is not None:
                self.funcs[-1].loc = self._em.locs.at(sub.location)
        self._writes, self._aliases = saved
        self.consts = []
        tf = self._sm.type_fn
        for name, sym in self._params.items():
            t = sym.type
            dt = tf(t.elementType) if tf is not None else None
            if dt is None or not getattr(t.elementType, "isIntegral", False):
                self.reporter.error(f"table {name}: unsupported element type {t.elementType}")
                continue
            self.consts.append(ProcConst(name=name, datatype=dt, left=t.range.left,
                                         right=t.range.right,
                                         values=[int(v.value) for v in sym.value.value]))

    def _write_multi(self, cls, blocks: List[ProcBlock]) -> None:
        """FW-E-WRITE-MULTI: a path (or a path and one under it) written by
        two step or comb blocks (task blocks write none: ``check_task_signal``)."""
        writers = [(b.name, b.writes) for b in blocks if b.kind != ProcKind.TASK]
        seen = set()
        for i, (na, wa) in enumerate(writers):
            for nb, wb in writers[i + 1:]:
                for pa in wa:
                    for pb in wb:
                        n = min(len(pa), len(pb))
                        if pa[:n] != pb[:n]:
                            continue
                        key = ".".join(pa if len(pa) <= len(pb) else pb)
                        if key in seen:
                            continue
                        seen.add(key)
                        self.reporter.error(
                            f"FW-E-WRITE-MULTI: {cls.name}.{key}: written by "
                            f"'{na}' and '{nb}'")

    def _reset_state(self, cls, blocks: List[ProcBlock]) -> None:
        sub = cls.find("reset_state")
        if sub is None or sub.body is None:
            return
        steps = [b for b in blocks if b.kind == ProcKind.STEP]
        stmts = sub.body
        items = list(stmts.list) if stmts.kind == pyslang.ast.StatementKind.List \
            else [stmts]
        if items and items[0].kind == pyslang.ast.StatementKind.Block:
            items = [items[0].body]
        for s in items:
            if s.kind == pyslang.ast.StatementKind.List:
                parts = list(s.list)
            else:
                parts = [s]
            for part in parts:
                self._writes = []
                ir = self._sm.map_statement(part)
                if ir is None:
                    continue
                ir = ir if isinstance(ir, list) else [ir]
                w = self._writes
                owner = [b for b in steps if all(p in b.writes for p in w)]
                if len(owner) != 1 and len(steps) == 1:
                    owner = steps
                if len(owner) != 1:
                    self.reporter.error(
                        f"{cls.name}: reset_state() statement '{part.syntax}' writes "
                        f"{['.'.join(p) for p in w]}, not the registers of one step block")
                    continue
                owner[0].reset_body.extend(ir)
