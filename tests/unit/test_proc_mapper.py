"""ProcMapper: step/comb/reset_state bodies of fw-hdl classes to ProcBlock IR."""
import os

import pytest

from zuspec.fe.sv import class_from_typedef, compile, extern_stub_bodies
from zuspec.fe.sv.proc_mapper import ProcMapper, field_index
from zuspec.ir.core.data_type import DataTypeInt
from zuspec.ir.core.expr import (AugOp, ExprAttribute, ExprAwait, ExprBin, ExprCall,
                                 ExprConstant, ExprHierarchical, ExprRefField,
                                 ExprRefLocal)
from zuspec.ir.core.fields import SignalDirection
from zuspec.ir.core.proc_block import ExprInReset, ProcKind
from zuspec.ir.core.stmt import (StmtAnnAssign, StmtAssign, StmtAugAssign, StmtExpr,
                                 StmtIf, StmtWhile)

SPEC = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", "..",
                                     "fw-hdl-spec"))
API = os.path.join(SPEC, "bindings", "sv")

pytestmark = pytest.mark.skipif(not os.path.isdir(API),
                                reason=f"fw-hdl-spec not found at {SPEC}")

SRC = '''`include "fw_hdl_macros.svh"
package p;
  import fw_hdl_pkg::*;
  class base_c extends fw_component;
    fw_output #(bit [7:0]) q;
  endclass
  class cnt extends base_c implements fw_step_if, fw_reset_state_if;
    `fw_component_utils(cnt)
    virtual function void reset_state();
      q.write(8'h5a);
    endfunction
    virtual function void step();
      if (!fw_domain #(fw_reset_kind)::in_reset(this))
        q.write(q.read() + 8'd1);
    endfunction
  endclass
  class two extends fw_component implements fw_comb_if, fw_reset_state_if;
    `fw_component_utils(two)
    fw_output #(bit) a, b, y;
    int n;
    virtual function void comb(); y.write(a.read() & b.read()); endfunction
    function void wr(); a.write(1'b1); endfunction
    function void rd(); b.write(1'b0); n = n + 1; endfunction
    virtual function void reset_state(); a.write(1'b0); b.write(1'b1); n = 0; endfunction
    `fw_step(wr)
    `fw_step(rd)
  endclass
  class multi extends fw_component implements fw_step_if, fw_comb_if;
    `fw_component_utils(multi)
    fw_output #(bit) a, y;
    function void h(int k); a.write(1'b1); if (k > 0) h(k - 1); endfunction
    virtual function void step(); h(2); endfunction
    virtual function void comb(); a.write(1'b0); y.write(1'b1); endfunction
  endclass
  class badw extends fw_component implements fw_step_if;
    `fw_component_utils(badw)
    fw_output #(bit) a;
    virtual function void step();
      fw_output #(bit) x;
      x = a;
      x.write(1'b1);
    endfunction
  endclass
  class tm extends fw_component implements fw_step_if, fw_run_if;
    `fw_component_utils(tm)
    fw_output #(bit) a, b;
    function void g(); if (fw_time::now() > 0) a.write(1'b1); endfunction
    virtual function void step(); g(); endfunction
    virtual task run(); b.write(1'b1); endtask
  endclass
  class tk extends fw_component implements fw_step_if, fw_comb_if, fw_run_if;
    `fw_component_utils(tk)
    fw_input #(bit) i;
    fw_output #(bit) a, b, y;
    virtual function void step(); a.write(1'b0); endfunction
    virtual function void comb(); y.write(i.read()); endfunction
    task put(); a.write(1'b1); b.write(i.read()); endtask
    virtual task run(); put(); y.write(1'b1); endtask
  endclass
  interface class api_if;
    pure virtual task xfer(output int y, input int x);
  endclass
  class ho extends fw_component implements fw_run_if;
    `fw_component_utils(ho)
    fw_port #(api_if) p;
    fw_from_sync #(int) q;
    fw_to_sync   #(int) r;
    virtual task run();
      api_if i = p.get_if();
      int x, y;
      forever begin q.get(x); i.xfer(y, x); r.put(y); end
    endtask
  endclass
  class hx extends fw_component implements api_if;
    `fw_component_utils(hx)
    fw_export #(api_if) t;
    fw_to_sync   #(int) q;
    fw_from_sync #(int) r;
    virtual task xfer(output int y, input int x); q.put(x); r.get(y); endtask
  endclass
  class hb extends fw_component implements fw_run_if;
    `fw_component_utils(hb)
    fw_port #(api_if) p;
    fw_from_sync #(int) q;
    virtual task run(); int x; q.get(x); x = p.get_if() == null; endtask
  endclass
  class tsx extends fw_component implements api_if, fw_run_if;
    `fw_component_utils(tsx)
    fw_export #(api_if) t;
    fw_input #(int) d;
    fw_output #(int) e [2];
    fw_from_sync #(int) q;
    int n;
    task helper(); e[1].write(n); endtask
    virtual task run(); int x; q.get(x); n = x; helper(); endtask
    virtual task xfer(output int y, input int x); y = d.read(); n = x; endtask
  endclass
  interface class fn_if;
    pure virtual function int peek();
    pure virtual function int count();
  endclass
  class fx extends fw_component implements fn_if;
    `fw_component_utils(fx)
    fw_export #(fn_if) t;
    fw_input #(int) d;
    int k;
    virtual function int peek(); return d.read() + k; endfunction
    virtual function int count(); return k; endfunction
  endclass
  // n++ and friends write n (FW-E-EMIT-RUN); each run() is otherwise a
  // hand-off (it takes from q)
  class ri extends fw_component implements fw_run_if;
    `fw_component_utils(ri)
    fw_from_sync #(int) q;
    int n;
    virtual task run(); int x; q.get(x); n++; endtask
  endclass
  class rd extends fw_component implements fw_run_if;
    `fw_component_utils(rd)
    fw_from_sync #(int) q;
    int n;
    virtual task run(); int x; q.get(x); --n; endtask
  endclass
  class rc extends fw_component implements fw_run_if;
    `fw_component_utils(rc)
    fw_from_sync #(int) q;
    int n;
    virtual task run(); int x; q.get(x); n += x; endtask
  endclass
  class rh extends fw_component implements fw_run_if;
    `fw_component_utils(rh)
    fw_from_sync #(int) q;
    int n;
    task bump(); n <<= 1; endtask
    virtual task run(); int x; q.get(x); bump(); endtask
  endclass
  class si extends fw_component implements fw_step_if;
    `fw_component_utils(si)
    int n, m, k, j;
    virtual function void step(); n++; ++m; k--; j ^= 3; endfunction
  endclass
endpackage
module __top; typedef p::cnt C; typedef p::two T; typedef p::multi M;
  typedef p::badw B; typedef p::tm TM; typedef p::tk TK; typedef p::ho HO;
  typedef p::hx HX; typedef p::hb HB; typedef p::tsx TSX; typedef p::fx FX;
  typedef p::ri RI; typedef p::rd RD; typedef p::rc RC; typedef p::rh RH;
  typedef p::si SI; endmodule
'''


@pytest.fixture(scope="module")
def comp():
    files = [os.path.join(API, "fw_hdl_pkg.sv")]
    first = compile(files, incdirs=[API], extra_text={"p.sv": SRC})
    stubs = extern_stub_bodies(first.trees, ["fw_hdl_pkg"])["fw_hdl_pkg"]
    return compile(files, incdirs=[API],
                   defines={"SV_WEAVE_INCLUDE_fw_hdl_pkg": '"fw_stub_bodies.svh"'},
                   include_text={"fw_stub_bodies.svh": stubs},
                   extra_text={"p.sv": SRC}).check().compilation


def _map(comp, t):
    m = ProcMapper()
    cls = class_from_typedef(comp, "__top", t)
    blocks = m.map(cls)
    assert not m.reporter.has_errors(), m.reporter.report()
    return cls, blocks


def test_step_and_reset_state(comp):
    cls, blocks = _map(comp, "C")
    assert field_index(cls) == {"q": 0}
    (b,) = blocks
    assert (b.name, b.kind, b.func, b.writes) == ("step", ProcKind.STEP, "step", [["q"]])
    (s,) = b.body
    assert isinstance(s, StmtIf), s
    assert isinstance(s.test.operand, ExprInReset), s.test
    assert s.test.operand.reset.target == []
    (a,) = s.body
    assert isinstance(a, StmtAssign) and isinstance(a.targets[0], ExprRefField)
    assert isinstance(a.value, ExprBin)
    (r,) = b.reset_body
    assert isinstance(r, StmtAssign) and r.targets[0].index == 0


def test_macro_blocks_split_reset_state(comp):
    cls, blocks = _map(comp, "T")
    by = {b.name: b for b in blocks}
    assert sorted(by) == ["comb", "rd", "wr"]
    assert by["comb"].kind == ProcKind.COMB and by["comb"].writes == [["y"]]
    assert by["wr"].kind == ProcKind.STEP and by["wr"].writes == [["a"]]
    assert by["rd"].writes == [["b"], ["n"]]
    assert len(by["wr"].reset_body) == 1
    assert len(by["rd"].reset_body) == 2
    assert by["comb"].reset_body == []


def _errs(comp, t, **kw):
    m = ProcMapper(**kw)
    blocks = m.map(class_from_typedef(comp, "__top", t))
    return blocks, [e.message for e in m.reporter.get_errors()]


def test_callee_writes_and_write_multi(comp):
    blocks, errs = _errs(comp, "M")
    by = {b.name: b for b in blocks}
    assert by["step"].writes == [["a"]]
    assert by["comb"].writes == [["a"], ["y"]]
    assert len(errs) == 1 and errs[0].startswith("FW-E-WRITE-MULTI: multi.a:"), errs


def test_unattributable_write(comp):
    _, errs = _errs(comp, "B")
    errs = [e for e in errs if e.startswith("FW-E-")]
    assert errs == ["FW-E-WRITE-PATH: badw.step: 'x.write(1'b1)' writes a target "
                    "that is not a path from the component"], errs


def test_emit_run_and_time(comp):
    blocks, errs = _errs(comp, "TM")
    assert errs == [], errs
    assert blocks[0].writes == [["a"]]
    assert (blocks[1].kind, blocks[1].writes) == (ProcKind.TASK, [["b"]])
    _, errs = _errs(comp, "TM", emit=True)
    codes = sorted(e.split(":")[0] for e in errs)
    assert codes == ["FW-E-EMIT-RUN", "FW-E-EMIT-TIME"], errs


def test_emit_run_handoff(comp):
    """A run() that only calls crossings and an API port (D7 of
    docs/design/xtor-shell-plan.md) emits: it is the bridge's, and stays a
    TASK block for check_task_signal, with its port call; tm's run() writes
    a pin and does not."""
    blocks, errs = _errs(comp, "HO", emit=True)
    assert errs == [], errs
    (t,) = [b for b in blocks if b.kind == ProcKind.TASK]
    assert (t.name, t.writes, t.reads) == ("run", [], [])
    assert [(list(u.path), u.method) for u in t.xing_uses] == [(["q"], "get"), (["r"], "put")]
    assert [(c.path, c.method) for c in t.port_calls] == [(["p"], "xfer")]


def _int(t):
    return DataTypeInt(bits=32, signed=True) if getattr(t, "isIntegral", False) else None


def _call(st):
    """(receiver, method, args) of an awaited call statement."""
    assert isinstance(st, StmtExpr) and isinstance(st.expr, ExprAwait), st
    c = st.expr.value
    assert isinstance(c, ExprCall) and isinstance(c.func, ExprAttribute), c
    v = c.func.value
    rcv = (v.index if isinstance(v, ExprRefField)
           else [e.name for e in v.elements] if isinstance(v, ExprHierarchical) else v)
    return rcv, c.func.attr, [a.name for a in c.args]


def test_task_code_run(comp):
    """T2 (xtor-shell-plan.md): run()'s code in the TASK block, crossing
    calls awaited on the crossing field, i = p.get_if(); i.xfer(...) as
    p.xfer(...) on the endpoint, i dropped."""
    m = ProcMapper(type_fn=_int, fields={"q": 0, "r": 1})
    blocks = m.map(class_from_typedef(comp, "__top", "HO"))
    assert m.reporter.errors == [], m.reporter.report()
    (t,) = blocks
    assert t.args == []
    decl = [s for s in t.body if isinstance(s, StmtAnnAssign)]
    assert [d.target.name for d in decl] == ["x", "y"]
    (w,) = [s for s in t.body if isinstance(s, StmtWhile)]
    assert [_call(s) for s in w.body] == [(0, "get", ["x"]), (["p"], "xfer", ["y", "x"]),
                                          (1, "put", ["y"])]


def test_task_code_export(comp):
    """An API task (an export's): its arguments, with direction and type."""
    m = ProcMapper(type_fn=_int, fields={"q": 0, "r": 1})
    blocks = m.map(class_from_typedef(comp, "__top", "HX"))
    assert m.reporter.errors == [], m.reporter.report()
    (t,) = blocks
    assert t.name == "xfer"
    assert [(a.arg, a.direction) for a in t.args] == [
        ("y", SignalDirection.OUTPUT), ("x", SignalDirection.INPUT)]
    assert all(isinstance(a.datatype, DataTypeInt) for a in t.args)
    assert [_call(s) for s in t.body] == [(0, "put", ["x"]), (1, "get", ["y"])]


def test_task_code_unmapped(comp):
    """get_if() other than as an API local's value or a receiver: no body,
    FW-W-TASK-MAP (a warning: the core still lowers)."""
    m = ProcMapper(type_fn=_int, fields={"q": 0})
    (t,) = m.map(class_from_typedef(comp, "__top", "HB"))
    assert t.body == [] and not m.reporter.has_errors()
    (w,) = m.reporter.get_warnings()
    assert w.message.startswith("FW-W-TASK-MAP: hb.run: "), w.message


def test_task_block(comp):
    """run() and the task it calls: a TASK block with its code (run's own:
    the call of put() and y's write), its reads and writes. A step block
    and run() writing a, and a comb block and run() writing y, are left to
    check_task_signal (task code writes no signal)."""
    blocks, errs = _errs(comp, "TK")
    assert errs == [], errs
    (t,) = [b for b in blocks if b.kind == ProcKind.TASK]
    assert (t.name, t.func, len(t.body)) == ("run", "run", 2)
    assert sorted(t.writes) == [["a"], ["b"], ["y"]]
    assert t.reads == [["i"]]


def test_task_signal_blocks(comp):
    """Step 9.2 (FW-E-TASK-SIGNAL): an export's API task that reads a pin
    and has no crossing is a TASK block too; a task run() calls is covered
    by run()'s block, an element write by its array. Task blocks list
    signals only: the field n is not in writes."""
    m = ProcMapper(type_fn=_int, fields={"t": 0, "d": 1, "e": 2, "q": 3, "n": 4})
    blocks = m.map(class_from_typedef(comp, "__top", "TSX"))
    assert m.reporter.errors == [], m.reporter.report()
    by = {b.name: b for b in blocks}
    assert sorted(by) == ["run", "xfer"]
    assert (by["run"].writes, by["run"].reads) == ([["e"]], [])
    assert (by["xfer"].writes, by["xfer"].reads) == ([], [["d"]])


def test_api_impls(comp):
    """Step 9.6: each API method the class implements that touches a signal
    or calls through a port is an ApiImpl, a task (tsx's xfer) or a
    function (fx's peek); one that touches only fields (count) is not."""
    m = ProcMapper(type_fn=_int, fields={"t": 0, "d": 1, "e": 2, "q": 3, "n": 4})
    m.map(class_from_typedef(comp, "__top", "TSX"))
    assert [(a.name, a.task, a.reads) for a in m.api_impls] == [("xfer", True, [["d"]])]
    m = ProcMapper(type_fn=_int, fields={"t": 0, "d": 1, "k": 2})
    assert m.map(class_from_typedef(comp, "__top", "FX")) == []
    assert m.reporter.errors == [], m.reporter.report()
    assert [(a.name, a.task, a.reads, a.writes) for a in m.api_impls] == [
        ("peek", False, [["d"]], [])]


@pytest.mark.parametrize("t,op", [("RI", AugOp.Add), ("RD", AugOp.Sub), ("RC", AugOp.Add)])
def test_run_incdec_compound(comp, t, op):
    """n++, --n and n += x in run() write the field n: run() is not a
    hand-off (FW-E-EMIT-RUN with emit=True, as for n = n + 1), and the
    task body maps (no FW-W-TASK-MAP) to a StmtAugAssign of n."""
    _, errs = _errs(comp, t)
    assert errs == [], errs
    _, errs = _errs(comp, t, emit=True)
    assert [e.split(":")[0] for e in errs] == ["FW-E-EMIT-RUN"], errs
    m = ProcMapper(type_fn=_int, fields={"q": 0, "n": 1})
    (b,) = m.map(class_from_typedef(comp, "__top", t))
    assert m.reporter.errors == [] and m.reporter.get_warnings() == [], m.reporter.report()
    a = b.body[-1]
    assert isinstance(a, StmtAugAssign) and a.op == op, a
    assert isinstance(a.target, ExprRefField) and a.target.index == 1, a.target
    # a field, not a signal: not in the task block's (signal) writes
    assert b.writes == []


def test_run_compound_in_callee(comp):
    """A compound assignment in a task run() calls is a write of run()."""
    _, errs = _errs(comp, "RH", emit=True)
    assert [e.split(":")[0] for e in errs] == ["FW-E-EMIT-RUN"], errs


def test_step_incdec_compound(comp):
    """n++, ++m, k--, j ^= 3 in step(): StmtAugAssign writes of each field,
    in the block's writes."""
    cls, (b,) = _map(comp, "SI")
    assert b.writes == [["n"], ["m"], ["k"], ["j"]]
    assert [(type(s), s.op, s.target.index) for s in b.body] == [
        (StmtAugAssign, AugOp.Add, 0), (StmtAugAssign, AugOp.Add, 1),
        (StmtAugAssign, AugOp.Sub, 2), (StmtAugAssign, AugOp.BitXor, 3)]
    assert [s.value.value for s in b.body] == [1, 1, 1, 3]
    assert all(isinstance(s.value, ExprConstant) for s in b.body)
