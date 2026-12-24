"""The ``rv_if`` channels of an elaborated top as ``ItemChannel``s.

A P-form or G-form top holds engines (``module_mapper.py``), ``rv_if``
instances that connect them, and ``rv_slot`` instances between two ``rv_if``s.
``ChannelMapper`` reads from the elaborated design who is at each end of a
channel and how much it holds:

- ``put_buf`` is ``BUF`` of the ``rv_if`` at the producer, ``get_buf`` that of
  the one at the consumer; they are not always the same ``rv_if``;
- an ``rv_slot``, or a module with nothing in it but one, joins two ``rv_if``s
  into one channel, one item deeper, that keeps the name of the first. A row
  of them is still one channel;
- an end at the pins is found from the ``assign``s between the ``rv_if``'s
  ``valid``, ``ready`` and ``data`` and the top's ports, each a plain name.

The top may be made of levels: modules that only hold and connect other
instances, to any depth, in instance arrays and generate blocks too. A level
leaves no trace in the result but the names: an instance or channel in it is
named by its path from the top (``ch[1].rd.cmd``), and a channel's end is the
engine that uses it, however many interface ports it is passed through.

``rv_if`` and ``rv_slot`` are library primitives: they are known by name, and
their bodies are not looked at. An end that is not one of these is refused,
with its source position, rather than given a capacity that is a guess.

With ``simulation=True``, for a model that is run and not made into hardware, a
level may also

- leave an interface port unused, as a simple model with the ports of a detailed
  one does: the channel's end is there and ``idle``;
- have ``initial`` blocks that do not wait. They are left out: what they work
  out reaches an engine only at a plain input, which the user of the model sets
  (``ModuleMapper(inputs=True)``)."""
from typing import Callable, Dict, List, Optional

import pyslang

from zuspec.ir.core.item_channel import ChannelEnd, ItemChannel
from zuspec.fe.sv.error import ErrorReporter
from zuspec.fe.sv.module_mapper import RV_IF, RV_MODPORTS, port_elements
from zuspec.fe.sv.source_loc import SourceLoc

_SK = pyslang.ast.SymbolKind
_ST = pyslang.ast.StatementKind
RV_SLOT = "rv_slot"
_ROLES = ("valid", "ready", "data")
#: What a module that only wraps a slot may have in it.
_PASSIVE = (_SK.Instance, _SK.Port, _SK.InterfacePort, _SK.Net, _SK.Variable, _SK.Parameter,
            _SK.TypeParameter, _SK.TypeAlias, _SK.ExplicitImport, _SK.WildcardImport)
#: Scopes in a module whose members are the module's own.
_GROUPS = (_SK.InstanceArray, _SK.GenerateBlock, _SK.GenerateBlockArray)
#: What a level may have in it: nothing that does something.
_LEVEL = _PASSIVE + (_SK.Genvar, _SK.TransparentMember, _SK.Subroutine, _SK.EmptyMember,
                     _SK.ElabSystemTask)


class _Net:
    """One ``rv_if`` instance and what is connected to it."""

    def __init__(self, sym, name):
        self.sym, self.name = sym, name
        par = {m.name: m for m in sym.body}
        self.params: Dict[str, Optional[int]] = {
            n: _int(par.get(n)) for n in ("BUF", "PUT_TASK", "GET_TASK")}
        t = par.get("T")
        self.item = t.targetType.type if t is not None and t.kind == _SK.TypeParameter else None
        self.ends = {"prod": [], "cons": []}    # (instance symbol, port name, slot?)
        self.levels = {"prod": [], "cons": []}  # (instance symbol, port name) of the levels it is passed to
        self.pins: Dict[str, str] = {}
        self.pin_side: Dict[str, str] = {}


def _int(p) -> Optional[int]:
    if p is None or p.kind != _SK.Parameter:
        return None
    try:
        return int(p.value.value)
    except (TypeError, ValueError):
        return None


def _members(scope):
    """The members of a module, those of its generate blocks and instance
    arrays among them."""
    for m in scope:
        if m.kind not in _GROUPS:
            yield m
        elif not getattr(m, "isUninstantiated", False):
            yield from _members(m)


def _insts(inst) -> list:
    return [m for m in _members(inst.body) if m.kind == _SK.Instance]


def _has_channels(inst) -> bool:
    """Is there an interface port or an ``rv_if`` at or in *inst*?"""
    return (any(p.kind == _SK.InterfacePort for p in inst.body)
            or any(m.definition.name == RV_IF or _has_channels(m) for m in _insts(inst)))


def _plain(e):
    """*e* without conversions that keep the bits, as logic to bit and back."""
    while e.kind == pyslang.ast.ExpressionKind.Conversion \
            and e.type.bitWidth == e.operand.type.bitWidth:
        e = e.operand
    return e


def _module(inst) -> str:
    """The module of *inst*, with its library if a `config` may have chosen it."""
    d = inst.definition
    lib = getattr(d, "sourceLibrary", None)
    return f"module {d.name}" + (f" of library {lib.name}" if lib and lib.name != "work" else "")


def _waits(block) -> bool:
    """Can the procedural *block* take time, or call a task, which could?"""
    found = []

    def visit(n):
        if n.kind in (_ST.Timed, _ST.Wait, _ST.WaitFork, _ST.WaitOrder):
            found.append(n)
        elif n.kind == pyslang.ast.ExpressionKind.Call and not n.isSystemCall \
                and n.subroutineKind == pyslang.ast.SubroutineKind.Task:
            found.append(n)

    block.body.visit(visit)
    return bool(found)


def _is_slot(inst) -> bool:
    if inst.definition.name == RV_SLOT:
        return True
    subs = [m for m in inst.body if m.kind == _SK.Instance]
    return (len(subs) == 1 and subs[0].definition.name == RV_SLOT
            and all(m.kind in _PASSIVE for m in inst.body))


class ChannelMapper:
    """Maps the channels of a top instance.

    ``type_fn`` maps a slang type to an IR type, as in ``ModuleMapper``.
    After ``map``, ``instances`` has the instance symbol of each engine by the
    name that ``ChannelEnd.inst`` gives it."""

    def __init__(self, type_fn: Callable, reporter: Optional[ErrorReporter] = None,
                 simulation: bool = False):
        self.type_fn = type_fn
        self.simulation = simulation
        self.reporter = reporter or ErrorReporter()
        self.instances: Dict[str, object] = {}

    def _err(self, sym, msg: str) -> None:
        loc = self._locs.at(sym.location)
        at = dict(file_path=loc.file, line=loc.line, column=loc.pos) if loc else {}
        self.reporter.error(f"{self._top}.{self._name(sym)}: {msg}", **at)

    def _name(self, sym) -> str:
        """The path of *sym* from the top."""
        return sym.hierarchicalPath[len(self._path) + 1:]

    def map(self, top) -> Optional[List[ItemChannel]]:
        """The channels of *top* (a slang ``InstanceSymbol``) in the order of
        their declaration; None, with errors in ``reporter``, if one of them
        cannot be mapped."""
        self._top, self._path = top.definition.name, top.hierarchicalPath
        self.instances = {}
        self._locs = SourceLoc(top.body.compilation.sourceManager)
        n = len(self.reporter.errors)
        nets, parts = {}, []
        self._walk(top, nets, parts)
        if len(self.reporter.errors) > n:
            return None         # without the refused parts each of their channels would lack an end
        slots = self._ends(parts, nets)
        if self.simulation:
            self._levels(top, nets)
        self._pins(top, nets)
        out = [self._chan(net, nets, slots) for net in nets.values()
               if not any(e[2] for e in net.ends["prod"])]
        seen = {x for ch in out if ch is not None for x in ch[1]}
        if len(self.reporter.errors) == n:
            for net in nets.values():
                if net.name not in seen:
                    self._err(net.sym, "a ring of slots, with no producer")
        if len(self.reporter.errors) > n:
            return None
        return [ch[0] for ch in out]

    def _walk(self, inst, nets: Dict[str, _Net], parts: list) -> None:
        """Adds the ``rv_if``s in *inst* to *nets* by name, and the engines and
        slots to *parts*, in the order of their declaration, through all levels."""
        for m in _insts(inst):
            if m.definition.name == RV_IF:
                net = nets[self._name(m)] = _Net(m, self._name(m))
                miss = [p for p, v in net.params.items() if v is None]
                if miss or net.item is None:
                    self._err(m, f"an {RV_IF} without {', '.join(miss or ['T'])}: how much "
                              "the channel holds, or of what, is not known")
            elif _is_slot(m) or not _insts(m):
                parts.append(m)
            elif _has_channels(m) and self._is_level(m):
                self._walk(m, nets, parts)

    def _is_level(self, inst) -> bool:
        """Does *inst*, which has instances inside, only connect them? If not,
        that is an error: what it does itself would be lost."""
        for m in _members(inst.body):
            if self.simulation and m.kind == _SK.ProceduralBlock and not _waits(m) \
                    and m.procedureKind == pyslang.ast.ProceduralBlockKind.Initial:
                continue
            if m.kind not in _LEVEL or getattr(m, "initializer", None) is not None \
                    and m.kind in (_SK.Net, _SK.Variable):
                self._err(inst, f"{_module(inst)} is neither an engine nor a slot: it has "
                          f"instances inside, and does something itself{self._line(m)}")
                return False
            if m.kind != _SK.Instance:
                continue
            for p in m.body:
                pc = m.getPortConnection(p) if p.kind == _SK.Port else None
                e = pc.expression if pc is not None else None
                if e is not None and p.direction == pyslang.ast.ArgumentDirection.In \
                        and getattr(_plain(e), "symbol", None) is None:
                    # such as another reset than the rest of the design has
                    self._err(m, f"port {p.name} is not connected to a plain name")
                    return False
        return True

    def _line(self, sym) -> str:
        loc = self._locs.at(sym.location)
        return f" in line {loc.line}" if loc else ""

    def _ends(self, parts, nets) -> Dict[str, str]:
        """Records the instances at each net's ends. Returns, for each slot
        between two nets, the net it takes from -> the net it feeds."""
        links = {}
        for m in parts:
            slot = _is_slot(m)
            at = {}
            for p in m.body:
                if p.kind != _SK.InterfacePort:
                    continue
                # slang gives the instance itself, behind the ports of all levels
                for name, ch in port_elements(m, p):
                    net = nets.get(self._name(ch)) if ch is not None else None
                    if net is None or p.modport not in RV_MODPORTS:
                        self._err(m, f"port {name} is not the prod or cons of an {RV_IF} "
                                  "in this top")
                        continue
                    net.ends[p.modport].append((m, name, slot))
                    at[p.modport] = net
            if at and not slot:
                self.instances[self._name(m)] = m
            if slot and len(at) == 2:
                links[at["cons"].name] = at["prod"].name
        return links

    def _levels(self, inst, nets) -> None:
        """Records at each net the levels it is passed to, the innermost last."""
        for m in _insts(inst):
            if m.definition.name == RV_IF or _is_slot(m) or not _insts(m):
                continue
            for p in m.body:
                if p.kind == _SK.InterfacePort and p.modport in RV_MODPORTS:
                    for name, ch in port_elements(m, p):
                        net = nets.get(self._name(ch)) if ch is not None else None
                        if net is not None:
                            net.levels[p.modport].append((m, name))
            self._levels(m, nets)

    def _pins(self, top, nets) -> None:
        """Finds the ports of the top that ``assign``s connect to a net."""
        ports = {f"{top.hierarchicalPath}.{m.name}": m.name for m in top.body
                 if m.kind == _SK.Port}
        roles = {f"{n.sym.hierarchicalPath}.{r}": (n, r) for n in nets.values() for r in _ROLES}

        def path(e):
            return str(getattr(getattr(_plain(e), "symbol", None), "hierarchicalPath", None))

        for m in _members(top.body):
            if m.kind != _SK.ContinuousAssign:
                continue
            lhs, rhs = path(m.assignment.left), path(m.assignment.right)
            for a, b, driven in ((lhs, rhs, True), (rhs, lhs, False)):
                if a in roles and b in ports:
                    net, role = roles[a]
                    # the producer drives valid and data, the consumer ready
                    net.pins[role] = ports[b]
                    net.pin_side[role] = "prod" if driven == (role != "ready") else "cons"

    def _end(self, net: _Net, side: str) -> Optional[ChannelEnd]:
        word = {"prod": "producer", "cons": "consumer"}[side]
        got = net.ends[side]
        if len(got) > 1:
            self._err(net.sym, f"{len(got)} {word}s: "
                      + ", ".join(f"{self._name(m)}.{p}" for m, p, _ in got))
            return None
        pins = {r: net.pins[r] for r in _ROLES if net.pin_side.get(r) == side}
        if got and pins:
            self._err(net.sym, f"both {self._name(got[0][0])}.{got[0][1]} and pins are its {word}")
            return None
        idle = net.levels[side][-1] if net.levels[side] and not got and not pins else None
        if not got and not idle and len(pins) != len(_ROLES):
            miss = [r for r in _ROLES if r not in pins]
            self._err(net.sym, f"no {word}: no instance, and no pin assigned by name to "
                      f"its {', '.join(miss)}")
            return None
        # The buffer is in the rv_if, behind the task: an engine needs it, and
        # a slot or the pins would drive the same signals.
        param = {"prod": "PUT_TASK", "cons": "GET_TASK"}[side]
        engine = bool(got) and not got[0][2] or bool(idle)
        if bool(net.params[param]) != engine:
            self._err(net.sym, f"{param} is {net.params[param]}, but its {word} is "
                      + ("an engine" if engine else "a slot" if got else "at the pins"))
            return None
        if idle:
            return ChannelEnd(inst=self._name(idle[0]), port=idle[1], idle=True)
        if got:
            return ChannelEnd(inst=self._name(got[0][0]), port=got[0][1])
        return ChannelEnd(pins=pins)

    def _chan(self, first: _Net, nets, slots):
        """The channel that starts at *first*, and the names of its nets."""
        names, last = [first.name], first
        prod = self._end(first, "prod")
        while last.name in slots:
            # both sides of the slot must be free of tasks
            ok = self._end(last, "cons")
            nxt = nets[slots[last.name]]
            if ok is None or self._end(nxt, "prod") is None:
                return None
            if not nxt.item.isMatching(last.item):
                self._err(nxt.sym, f"its items are {nxt.item}, those of {last.name}, "
                          f"on the other side of a slot, {last.item}")
                return None
            last = nxt
            names.append(last.name)
        cons = self._end(last, "cons")
        if prod is None or cons is None:
            return None
        ch = ItemChannel(
            name=first.name, item_type=self.type_fn(first.item), producer=prod, consumer=cons,
            put_buf=0 if prod.is_pins else first.params["BUF"],
            get_buf=0 if cons.is_pins else last.params["BUF"],
            slots=len(names) - 1)
        ch.loc = self._locs.at(first.sym.location)
        return ch, names
