"""P-form modules as components (fw-hdl gpform-frontend-scoping.md §3).

A P-form module (fw-verilog-axi ``docs/elastic-rtl-logical-style.md``) is
one sequential ``always`` process that moves items with blocking ``get``/
``put`` on ``rv_if`` channel ports::

    module rd_addr (input logic clk, input logic rst,
                    rv_if.cons desc, rv_if.prod cmd);
        always begin
            rd_desc_t d;
            desc.get(d);
            ...
            cmd.put(c);
        end
    endmodule

It is the module form of a class with a ``run()`` task, and maps to the
same IR as one:

- an ``rv_if.cons`` port is a std ``fw_get_if`` port, an ``rv_if.prod``
  port a std ``fw_put_if`` port (``ApiEndpoint`` kind ``port``, api scope
  ``fw_hdl_std_pkg``, ``api_params['T']`` the item type of the ``rv_if``
  instance connected to it). ``rv_if`` is a library primitive: it is not
  elaborated, its ``get``/``put`` are the endpoint's;
- the ``always`` block is ``ProcBlock(name='run', kind=TASK, lower=True)``:
  its leading declarations (block-static, so they persist across
  iterations, as a task's locals declared before its ``forever``) and then
  ``forever`` around the rest;
- ``clk``/``rst`` are the component's clock and reset (its domain, from
  the parent), not fields.

A **G-form** module (``docs/elastic-rtl-logical-style.md``: one
``always_ff`` of guarded actions on the non-blocking rv_if API) maps to the
same endpoints and one step block (``ProcBlock(name='actions', kind=STEP)``),
the input of the ``guarded_to_task`` pass (scoping §4):

- ``if (rst) R else A``: ``R`` is ``reset_body``; a top-level ``!rst &&``
  guard conjunct (a module without a reset branch) is dropped;
- each ``if (g) begin : name ... end`` of ``A`` is a ``StmtIf`` with
  ``pragmas['fw_action'] = name``; ``x <= v`` is a ``StmtAssign`` with
  ``pragmas['nonblocking']``;
- ``ch.has``/``ch.item``/``ch.room`` are calls with no arguments,
  ``ch.load(v)``/``ch.pop()`` calls, on the port (``PortCall``s);
- module variables are declarations at the head of the body (state);
  an ``assign``ed variable and an initialized ``wire`` are substituted at
  their uses; the module's functions go to ``proc_funcs``.

``(* fw_choice *)`` before ``module`` says that the module's result may depend
on when items arrive (an arbiter): ``pragmas['fw_choice']`` of its block.

Parameters and localparams are folded: the module is mapped as an
elaborated instance (pyslang ``InstanceSymbol``)."""
from typing import Callable, List, Optional

from types import SimpleNamespace
import pyslang

from zuspec.ir.core.base import Loc
from zuspec.ir.core.data_type import DataTypeArray, DataTypeComponent
from zuspec.ir.core.expr import (ExprAttribute, ExprBin, ExprCall, ExprConstant,
                                 ExprHierarchical, ExprRefLocal, ExprRefUnresolved, ExprUnary, BinOp, UnaryOp,
                                 ExprBool, BoolOp)
from zuspec.ir.core.protocol_hub import ApiEndpoint
from zuspec.ir.core.proc_block import PortCall, ProcBlock, ProcKind
from zuspec.ir.core.stmt import StmtAnnAssign, StmtIf, StmtWhile
from zuspec.fe.sv.config import SVToZuspecConfig
from zuspec.fe.sv.error import ErrorReporter
from zuspec.fe.sv.proc_mapper import ProcMapper
from zuspec.fe.sv.source_loc import SourceLoc

_SK = pyslang.ast.SymbolKind
_STK = pyslang.ast.StatementKind

#: rv_if modport -> (std API, the P-form methods callable on it)
RV_MODPORTS = {"cons": ("fw_get_if", frozenset({"get"})),
               "prod": ("fw_put_if", frozenset({"put"}))}
RV_IF = "rv_if"
STD_SCOPE = "fw_hdl_std_pkg"
#: The attribute of a module whose result may depend on time.
CHOICE = "fw_choice"
CLOCK_RESET = ("clk", "rst")
#: rv_if modport -> the G-form (non-blocking) API usable on it
G_MODPORTS = {"cons": frozenset({"has", "item", "pop"}),
              "prod": frozenset({"room", "load"})}


def rv_item_type(inst, port):
    """The slang item type ``T`` of the ``rv_if`` instance connected to
    interface port *port* of instance *inst*, or None."""
    pc = inst.getPortConnection(port)
    ic = getattr(pc, "ifaceConn", None) if pc is not None else None
    ch = ic[0] if isinstance(ic, tuple) else ic
    body = getattr(ch, "body", None)
    if body is None:
        return None
    t = next((s for s in body if s.kind == _SK.TypeParameter and s.name == "T"), None)
    return t.targetType.type if t is not None else None


def _calls(x, out: List[PortCall]) -> None:
    """The calls on a single-name receiver in IR *x* (``p.get(..)``), once
    each, in order."""
    if isinstance(x, ExprCall) and isinstance(x.func, ExprAttribute) \
            and isinstance(x.func.value, ExprHierarchical) \
            and len(x.func.value.elements) == 1:
        pc = PortCall(path=[x.func.value.elements[0].name], method=x.func.attr)
        if not any(p.path == pc.path and p.method == pc.method for p in out):
            out.append(pc)
    if isinstance(x, list):
        for y in x:
            _calls(y, out)
    elif hasattr(x, "__dataclass_fields__"):
        for f in x.__dataclass_fields__:
            v = getattr(x, f, None)
            if isinstance(v, (list,)) or hasattr(v, "__dataclass_fields__"):
                _calls(v, out)


class ModuleMapper:
    """Maps an elaborated P-form module instance to a ``DataTypeComponent``.

    :param type_fn: maps a slang type to an IR type (a block local's, and
        a port's item type)
    :param name: the component's IR type name (default: the module's)"""

    def __init__(self, type_fn: Callable, reporter: Optional[ErrorReporter] = None,
                 config: Optional[SVToZuspecConfig] = None):
        self.type_fn = type_fn
        self.reporter = reporter or ErrorReporter()
        self.config = config or SVToZuspecConfig()

    def _err(self, where: str, msg: str, loc=None) -> None:
        self.reporter.error(f"FW-E-PFORM: {where}: {msg}", *(
            (loc.file, loc.line, loc.pos) if loc is not None else ()))

    def _errs(self, where: str, errors, pb) -> None:
        """The errors of mapping process *pb*, each where it was found."""
        self._locs.fill_errors(errors, self._locs.at(pb.location))
        for e in errors:
            self._err(where, e.message, Loc(e.file_path, e.line, e.column)
                      if e.line is not None else None)

    def _array(self, pm, v) -> Optional[StmtAnnAssign]:
        """``T mem [N]`` of a G-form module: a ``DataTypeArray`` of its element type."""
        t = v.type.canonicalType
        lo, hi = sorted((t.range.left, t.range.right))
        if lo != 0 or v.initializer is not None:
            pm._sm.error_reporter.error(
                f"array '{v.name}': " + ("its indices do not start at 0" if lo else
                                         "an initial value is not supported"))
            return None
        inner = type(t.elementType.canonicalType).__name__.endswith("UnpackedArrayType")
        item = None if inner else self.type_fn(t.elementType)
        if item is None:
            pm._sm.error_reporter.error(f"Unsupported element type of array {v.name}: {t.elementType}")
            return None
        return StmtAnnAssign(target=ExprRefLocal(name=v.name), annotation=ExprRefUnresolved(name=""),
                             value=None, ir_type=DataTypeArray(element_type=item, size=hi + 1))

    def _state_decls(self, pm, state, arrays: bool = False) -> list:
        """The module's variables as declarations."""
        decls = []
        for v in state:
            if arrays and type(v.type.canonicalType).__name__ == "FixedSizeUnpackedArrayType":
                d = self._array(pm, v)
            else:
                d = pm._sm._map_var_decl(SimpleNamespace(symbol=v))
            if d is not None:
                self._locs.fill(d, self._locs.at(v.location))
                decls.append(d)
        return decls

    def map(self, inst, name: Optional[str] = None) -> Optional[DataTypeComponent]:
        self._locs = SourceLoc(inst.body.compilation.sourceManager)
        comp = self._map(inst, name)
        if comp is not None:
            comp.loc = self._locs.at(inst.definition.location)
            if _marked(inst, CHOICE):
                for blk in comp.proc_blocks:
                    blk.pragmas[CHOICE] = True
        return comp

    def _map(self, inst, name: Optional[str]) -> Optional[DataTypeComponent]:
        mod = inst.definition.name
        body = inst.body
        eps: List[ApiEndpoint] = []
        ifports = {}
        always, always_ff, assigns, nets = [], [], [], []
        state = []          # module-level variables: the process's state
        for m in body:
            k = m.kind
            if k == _SK.InterfacePort:
                if m.interfaceDef is None or m.interfaceDef.name != RV_IF \
                        or m.modport not in RV_MODPORTS:
                    self._err(f"{mod}.{m.name}", "an interface port other than "
                              "rv_if.cons/rv_if.prod")
                    continue
                api, meths = RV_MODPORTS[m.modport]
                t = rv_item_type(inst, m)
                if t is None:
                    self._err(f"{mod}.{m.name}", "the item type of the rv_if connected "
                              "here is not known")
                    continue
                eps.append(ApiEndpoint(name=m.name, kind="port", api=api,
                                       api_params={"T": self.type_fn(t)},
                                       api_scope=STD_SCOPE))
                eps[-1].loc = self._locs.at(m.location)
                ifports[m.name] = (meths, G_MODPORTS[m.modport])
            elif k == _SK.Port:
                if m.name not in CLOCK_RESET:
                    self._err(f"{mod}.{m.name}", "a pin port other than clk/rst (a "
                              "P-form module talks through rv_if ports only)")
            elif k == _SK.ProceduralBlock:
                if m.procedureKind == pyslang.ast.ProceduralBlockKind.AlwaysFF:
                    always_ff.append(m)
                    continue
                if m.procedureKind != pyslang.ast.ProceduralBlockKind.Always:
                    self._err(mod, f"a {m.procedureKind.name} block (a P-form module "
                              "has one sequential always process)")
                    continue
                always.append(m)
            elif k == _SK.Variable:
                # Written only by the one process (no assign, no other
                # block): a local of run() declared before its loop, so it
                # keeps its value from one iteration to the next.
                state.append(m)
            elif k == _SK.ContinuousAssign:
                assigns.append(m)
            elif k == _SK.Net and m.name not in CLOCK_RESET:
                nets.append(m)
            elif k == _SK.Instance:
                self._err(f"{mod}.{m.name}", "an instance in a P-/G-form module")
        if always_ff:
            return self._gmodule(mod, name, inst, eps, ifports, always + always_ff,
                                 state, assigns, nets)
        ifports = {n: v[0] for n, v in ifports.items()}
        for m in assigns + nets:
            self._err(f"{mod}.{m.name}" if m.name else mod,
                      f"{m.kind.name} at module level is not P-form")
        if len(always) != 1:
            self._err(mod, f"{len(always)} always blocks (a P-form module has one)")
            return None
        blk, funcs, consts = self._run(mod, always[0], ifports, state)
        if blk is None:
            return None
        return DataTypeComponent(name=name or mod, super=None, fields=[],
                                 api_endpoints=eps, proc_blocks=[blk],
                                 proc_funcs=funcs, proc_consts=consts)

    def _run(self, mod: str, pb, ifports, state=()):
        """The process (None after an error), and the functions and tables it uses."""
        s = pb.body
        if s.kind == _STK.Timed:
            self._err(mod, "a timed always (@...): a P-form process waits only in get/put")
            return None, [], []
        stmts = [s]
        if s.kind == _STK.Block:
            s = s.body
            stmts = list(s.list) if s.kind == _STK.List else [s]
        n = 0
        while n < len(stmts) and stmts[n].kind == _STK.VariableDeclaration:
            n += 1
        rep = ErrorReporter()
        pm = ProcMapper(config=self.config, reporter=rep, fields={}, emit=True,
                        type_fn=self.type_fn, lower_run=True)
        pm._em.error_reporter = pm._sm.error_reporter = rep
        pm._em.locs = self._locs
        pm._aliases, pm._ifports = {}, dict(ifports)
        try:
            decls = self._state_decls(pm, state)
            for d in stmts[:n]:
                # Declared before the loop below: right for a static local only.
                if d.symbol.lifetime == pyslang.ast.VariableLifetime.Automatic:
                    rep.error(f"local '{d.symbol.name}' is automatic at the top of the always "
                              f"block, so it is new in each pass: make it static, and assign "
                              f"its first value in a statement")
                    self._locs.fill_errors(rep.errors, self._locs.at(d.sourceRange.start))
            pm._sm.static_init = True
            decls += pm._sm.map_statements(stmts[:n])
            pm._sm.static_init = False
            loop = pm._sm.map_statements(stmts[n:])
            pm._pkg_funcs()
        except Exception as e:      # an unmapped construct
            rep.error(str(e))
        self._errs(f"{mod}: always", rep.errors, pb)
        if rep.has_errors():
            return None, [], []
        body = decls + [StmtWhile(test=ExprConstant(value=True), body=loop, orelse=[])]
        loc = self._locs.at(pb.location)
        self._locs.fill(body, loc)
        calls: List[PortCall] = []
        _calls(body, calls)
        calls = [c for c in calls if c.path[0] in ifports]
        blk = ProcBlock(name="run", kind=ProcKind.TASK, func="run", body=body, args=[], loc=loc,
                        writes=[], reads=[], xing_uses=[], port_calls=calls, lower=True)
        return blk, pm.funcs, pm.consts

    # -- G-form ---------------------------------------------------------

    def _gmodule(self, mod, name, inst, eps, ifports, blocks, state, assigns, nets):
        if len(blocks) != 1 or blocks[0].procedureKind != pyslang.ast.ProceduralBlockKind.AlwaysFF:
            self._err(mod, f"{len(blocks)} processes (a G-form module has one always_ff)")
            return None
        subst = {}
        for a in assigns:
            e = a.assignment
            if e.left.kind != pyslang.ast.ExpressionKind.NamedValue:
                self._err(mod, f"'assign {e.syntax}': only to a whole variable")
                return None
            subst[str(e.left.symbol.hierarchicalPath)] = e.right
        for n in nets:
            if n.initializer is None:
                self._err(f"{mod}.{n.name}", "a wire with no value (G-form: 'wire x = e')")
                return None
            subst[str(n.hierarchicalPath)] = n.initializer
        state = [v for v in state if str(v.hierarchicalPath) not in subst]
        blk, funcs, consts = self._actions(mod, blocks[0], {n: v[1] for n, v in ifports.items()},
                                           state, subst)
        if blk is None:
            return None
        return DataTypeComponent(name=name or mod, super=None, fields=[], api_endpoints=eps,
                                 proc_blocks=[blk], proc_funcs=funcs, proc_consts=consts)

    def _actions(self, mod, pb, ifports, state, subst):
        s = pb.body
        if s.kind == _STK.Timed:
            s = s.stmt
        if s.kind == _STK.Block and len(_flat(s)) == 1:     # begin if (rst) .. end
            s = _flat(s)[0]
        reset_s, acts = None, s
        if s.kind == _STK.Conditional and len(s.conditions) == 1 \
                and _is_rst(s.conditions[0].expr):
            reset_s, acts = s.ifTrue, s.ifFalse
        rep = ErrorReporter()
        pm = ProcMapper(config=self.config, reporter=rep, fields={}, emit=True,
                        type_fn=self.type_fn, lower_run=True)
        pm._em.error_reporter = pm._sm.error_reporter = rep
        pm._em.locs = self._locs
        pm._aliases, pm._ifports, pm._subst = {}, dict(ifports), subst
        decls, reset, body = [], [], []
        try:
            decls = self._state_decls(pm, state, arrays=True)
            if reset_s is not None:
                reset = pm._sm.map_statements([reset_s])
            for a in _flat(acts):
                lbl = _action_name(a)
                if lbl is None:
                    rep.error(f"'{str(a.syntax).strip()[:60]}': a statement other than a "
                              f"guarded action 'if (g) begin : name ... end'")
                    continue
                st = pm._sm.map_statements([a])
                if len(st) != 1 or not isinstance(st[0], StmtIf):
                    continue
                st = st[0]
                st.test = _strip_not_rst(st.test)
                st.pragmas["fw_action"] = lbl
                body.append(st)
            pm._pkg_funcs()
        except Exception as e:      # an unmapped construct
            rep.error(str(e))
        if not rep.has_errors() and _uses_rst(body):
            rep.error("rst read outside the reset branch and the guards' leading '!rst &&'")
        self._errs(f"{mod}: always_ff", rep.errors, pb)
        if rep.has_errors():
            return None, [], []
        calls: List[PortCall] = []
        _calls(body, calls)
        calls = [c for c in calls if c.path[0] in ifports]
        blk = ProcBlock(name="actions", kind=ProcKind.STEP, body=decls + body,
                        loc=self._locs.at(pb.location),
                        reset_body=reset, writes=[], reads=[], xing_uses=[],
                        port_calls=calls)
        return blk, pm.funcs, getattr(pm, "consts", [])


def _marked(inst, name: str) -> bool:
    """Whether the module has the attribute ``(* name *)``, and not ``= 0``."""
    return any(a.name == name and a.value.isTrue()
               for a in inst.body.compilation.getAttributes(inst.definition))


def _is_rst(e) -> bool:
    return e.kind == pyslang.ast.ExpressionKind.NamedValue and e.symbol.name == "rst"


def _flat(s) -> list:
    """The statements of a block / list *s* (none for None)."""
    if s is None:
        return []
    if s.kind == _STK.Block:
        return _flat(s.body)
    if s.kind == _STK.List:
        return [y for x in s.list for y in _flat(x)]
    return [s]


def _action_name(s) -> Optional[str]:
    """The label of a guarded action ``if (g) begin : name ... end``."""
    if s.kind != _STK.Conditional or s.ifFalse is not None or len(s.conditions) != 1:
        return None
    t = s.ifTrue
    if t.kind != _STK.Block or t.blockSymbol is None or not t.blockSymbol.name:
        return None
    return t.blockSymbol.name


def _not_rst(e) -> bool:
    return isinstance(e, ExprUnary) and e.op == UnaryOp.Not \
        and isinstance(e.operand, ExprRefLocal) and e.operand.name == "rst"


def _strip_not_rst(e):
    """*e* without a leading ``!rst &&`` conjunct."""
    if isinstance(e, ExprBool) and e.op == BoolOp.And and e.values:
        if _not_rst(e.values[0]):
            rest = e.values[1:]
            return rest[0] if len(rest) == 1 else ExprBool(op=e.op, values=rest, loc=e.loc)
        return ExprBool(op=e.op, values=[_strip_not_rst(e.values[0])] + e.values[1:], loc=e.loc)
    if isinstance(e, ExprBin) and e.op == BinOp.And:
        if _not_rst(e.lhs):
            return e.rhs
        return ExprBin(lhs=_strip_not_rst(e.lhs), op=e.op, rhs=e.rhs, loc=e.loc)
    return e


def _uses_rst(x) -> bool:
    if isinstance(x, ExprRefLocal):
        return x.name == "rst"
    if isinstance(x, list):
        return any(_uses_rst(y) for y in x)
    if hasattr(x, "__dataclass_fields__"):
        return any(_uses_rst(getattr(x, f, None)) for f in x.__dataclass_fields__)
    if isinstance(x, dict):
        return False
    return False
