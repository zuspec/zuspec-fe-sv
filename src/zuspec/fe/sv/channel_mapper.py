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

``rv_if`` and ``rv_slot`` are library primitives: they are known by name, and
their bodies are not looked at. An end that is not one of these is refused,
with its source position, rather than given a capacity that is a guess."""
from typing import Callable, Dict, List, Optional

import pyslang

from zuspec.ir.core.item_channel import ChannelEnd, ItemChannel
from zuspec.fe.sv.error import ErrorReporter
from zuspec.fe.sv.module_mapper import RV_IF, RV_MODPORTS
from zuspec.fe.sv.source_loc import SourceLoc

_SK = pyslang.ast.SymbolKind
RV_SLOT = "rv_slot"
_ROLES = ("valid", "ready", "data")
#: What a module that only wraps a slot may have in it.
_PASSIVE = (_SK.Instance, _SK.Port, _SK.InterfacePort, _SK.Net, _SK.Variable, _SK.Parameter,
            _SK.TypeParameter, _SK.TypeAlias, _SK.ExplicitImport, _SK.WildcardImport)


class _Net:
    """One ``rv_if`` instance and what is connected to it."""

    def __init__(self, sym):
        self.sym, self.name = sym, sym.name
        par = {m.name: m for m in sym.body}
        self.params: Dict[str, Optional[int]] = {
            n: _int(par.get(n)) for n in ("BUF", "PUT_TASK", "GET_TASK")}
        t = par.get("T")
        self.item = t.targetType.type if t is not None and t.kind == _SK.TypeParameter else None
        self.ends = {"prod": [], "cons": []}    # (instance symbol, port name, slot?)
        self.pins: Dict[str, str] = {}
        self.pin_side: Dict[str, str] = {}


def _int(p) -> Optional[int]:
    if p is None or p.kind != _SK.Parameter:
        return None
    try:
        return int(p.value.value)
    except (TypeError, ValueError):
        return None


def _is_slot(inst) -> bool:
    if inst.definition.name == RV_SLOT:
        return True
    subs = [m for m in inst.body if m.kind == _SK.Instance]
    return (len(subs) == 1 and subs[0].definition.name == RV_SLOT
            and all(m.kind in _PASSIVE for m in inst.body))


class ChannelMapper:
    """Maps the channels of a top instance.

    ``type_fn`` maps a slang type to an IR type, as in ``ModuleMapper``."""

    def __init__(self, type_fn: Callable, reporter: Optional[ErrorReporter] = None):
        self.type_fn = type_fn
        self.reporter = reporter or ErrorReporter()

    def _err(self, sym, msg: str) -> None:
        loc = self._locs.at(sym.location)
        at = dict(file_path=loc.file, line=loc.line, column=loc.pos) if loc else {}
        self.reporter.error(f"{self._top}.{sym.name}: {msg}", **at)

    def map(self, top) -> Optional[List[ItemChannel]]:
        """The channels of *top* (a slang ``InstanceSymbol``) in the order of
        their declaration; None, with errors in ``reporter``, if one of them
        cannot be mapped."""
        self._top = top.definition.name
        self._locs = SourceLoc(top.body.compilation.sourceManager)
        n = len(self.reporter.errors)
        nets = self._nets(top)
        slots = self._ends(top, nets)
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

    def _nets(self, top) -> Dict[str, _Net]:
        nets = {}
        for m in top.body:
            if m.kind == _SK.Instance and m.definition.name == RV_IF:
                net = nets[m.name] = _Net(m)
                miss = [p for p, v in net.params.items() if v is None]
                if miss or net.item is None:
                    self._err(m, f"an {RV_IF} without {', '.join(miss or ['T'])}: how much "
                              "the channel holds, or of what, is not known")
            elif m.kind in (_SK.InstanceArray, _SK.GenerateBlock, _SK.GenerateBlockArray):
                self._err(m, "an instance array or a generate block in a top")
        return nets

    def _ends(self, top, nets) -> Dict[str, str]:
        """Records the instances at each net's ends. Returns, for each slot
        between two nets, the net it takes from -> the net it feeds."""
        links = {}
        for m in top.body:
            if m.kind != _SK.Instance or m.definition.name == RV_IF:
                continue
            slot = _is_slot(m)
            at = {}
            for p in m.body:
                if p.kind != _SK.InterfacePort:
                    continue
                pc = m.getPortConnection(p)
                ic = getattr(pc, "ifaceConn", None) if pc is not None else None
                ch = ic[0] if isinstance(ic, tuple) else ic
                net = nets.get(getattr(ch, "name", None))
                if net is None or p.modport not in RV_MODPORTS:
                    self._err(m, f"port {p.name} is not the prod or cons of an {RV_IF} "
                              "of this top")
                    continue
                net.ends[p.modport].append((m, p.name, slot))
                at[p.modport] = net
            if at and not slot and any(s.kind == _SK.Instance for s in m.body):
                self._err(m, "neither an engine nor a slot: it has instances inside")
            if slot and len(at) == 2:
                links[at["cons"].name] = at["prod"].name
        return links

    def _pins(self, top, nets) -> None:
        """Finds the ports of the top that ``assign``s connect to a net."""
        ports = {f"{top.hierarchicalPath}.{m.name}": m.name for m in top.body
                 if m.kind == _SK.Port}
        roles = {f"{n.sym.hierarchicalPath}.{r}": (n, r) for n in nets.values() for r in _ROLES}

        def path(e):
            # logic to bit and back: the same bits
            while e.kind == pyslang.ast.ExpressionKind.Conversion \
                    and e.type.bitWidth == e.operand.type.bitWidth:
                e = e.operand
            return str(getattr(getattr(e, "symbol", None), "hierarchicalPath", None))

        for m in top.body:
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
                      + ", ".join(f"{m.name}.{p}" for m, p, _ in got))
            return None
        pins = {r: net.pins[r] for r in _ROLES if net.pin_side.get(r) == side}
        if got and pins:
            self._err(net.sym, f"both {got[0][0].name}.{got[0][1]} and pins are its {word}")
            return None
        if not got and len(pins) != len(_ROLES):
            miss = [r for r in _ROLES if r not in pins]
            self._err(net.sym, f"no {word}: no instance, and no pin assigned by name to "
                      f"its {', '.join(miss)}")
            return None
        # The buffer is in the rv_if, behind the task: an engine needs it, and
        # a slot or the pins would drive the same signals.
        param = {"prod": "PUT_TASK", "cons": "GET_TASK"}[side]
        engine = bool(got) and not got[0][2]
        if bool(net.params[param]) != engine:
            self._err(net.sym, f"{param} is {net.params[param]}, but its {word} is "
                      + ("an engine" if engine else "a slot" if got else "at the pins"))
            return None
        if got:
            return ChannelEnd(inst=got[0][0].name, port=got[0][1])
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
