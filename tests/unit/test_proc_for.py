"""ProcMapper: SV ``for`` loops (fw-hdl run-lowering P1) in step() and
run(), and the package functions and tables a step block uses."""
import os

import pytest

from zuspec.fe.sv import class_from_typedef, compile, extern_stub_bodies
from zuspec.fe.sv.proc_mapper import ProcMapper
from zuspec.ir.core.data_type import DataTypeInt
from zuspec.ir.core.expr import (BinOp, ExprBin, ExprCall, ExprConcat, ExprConstant,
                                 ExprPartSelect, ExprRefLocal, ExprRefParam)
from zuspec.ir.core.stmt import StmtAnnAssign, StmtAugAssign, StmtFor, StmtReturn

SPEC = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", "..",
                                     "fw-hdl-spec"))
API = os.path.join(SPEC, "bindings", "sv")

pytestmark = pytest.mark.skipif(not os.path.isdir(API),
                                reason=f"fw-hdl-spec not found at {SPEC}")

SRC = '''`include "fw_hdl_macros.svh"
package p;
  import fw_hdl_pkg::*;
  localparam bit [1:0] T [4] = '{3, 2, 1, 0};
  localparam int N = 4;
  function automatic bit [3:0] rev(bit [3:0] x);
    bit [3:0] y;
    for (int i = 0; i < N; i++)
      y[i] = x[T[i]];
    return {y[1:0], y[3 -: 2]};
  endfunction
  class fs extends fw_component implements fw_step_if;
    `fw_component_utils(fs)
    fw_input  #(bit [3:0]) a;
    fw_output #(bit [3:0]) o;
    int n;
    virtual function void step();
      int k;
      for (int j = 7; j >= 0; j -= 2) n += j;
      for (k = 1; k <= 3; k++) n += k;
      o.write(rev(a.read()));
    endfunction
  endclass
  class fr extends fw_component implements fw_run_if;
    `fw_component_utils(fr)
    fw_from_sync #(int) q;
    fw_to_sync   #(int) r;
    virtual task run();
      int x;
      forever begin
        q.get(x);
        for (int i = 0; i < 3; i++) x += i;
        r.put(x);
      end
    endtask
  endclass
  class fb extends fw_component implements fw_step_if;
    `fw_component_utils(fb)
    int n;
    virtual function void step();
      for (int i = 0; i != 4; i++) n += i;
    endfunction
  endclass
  class fa extends fw_component implements fw_run_if;
    `fw_component_utils(fa)
    fw_from_sync #(int) q;
    fw_to_sync   #(int) r;
    virtual task run();
      int x;
      (* fw_ii = 1 *) forever begin
        q.get(x);
        (* fw_unroll, fw_stage = "c" *) for (int i = 0; i < 3; i++) x += i;
        r.put(x);
      end
    endtask
  endclass
endpackage
module __top; typedef p::fs FS; typedef p::fr FR; typedef p::fb FB; typedef p::fa FA; endmodule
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


def _type(t):
    if not getattr(t, "isIntegral", False):
        return None
    return DataTypeInt(bits=t.bitWidth, signed=t.isSigned)


def _range(s):
    """(loop variable, start, stop, step) of a ``StmtFor`` over range()."""
    assert isinstance(s, StmtFor) and isinstance(s.iter, ExprCall), s
    assert s.iter.func.name == "range", s.iter
    return (s.target.name,) + tuple(s.iter.args)


def _const(e):
    assert isinstance(e, ExprConstant), e
    return e.value


def test_for_in_step(comp):
    """Counting down with ``-=`` and ``>=`` (stop one below the bound), and
    a loop variable declared outside the loop with ``<=`` (stop one above)."""
    m = ProcMapper(type_fn=_type, fields={"a": 0, "o": 1, "n": 2})
    (b,) = m.map(class_from_typedef(comp, "__top", "FS"))
    assert not m.reporter.has_errors(), m.reporter.report()
    fors = [s for s in b.body if isinstance(s, StmtFor)]
    assert len(fors) == 2
    v, a, z, k = _range(fors[0])
    assert (v, _const(a), _const(k)) == ("j", 7, -2)
    assert isinstance(z, ExprBin) and z.op == BinOp.Sub and _const(z.lhs) == 0, z
    v, a, z, k = _range(fors[1])
    assert (v, _const(a), _const(k)) == ("k", 1, 1)
    assert isinstance(z, ExprBin) and z.op == BinOp.Add and _const(z.lhs) == 3, z
    # the declared loop variable j is declared before its loop
    decls = [s.target.name for s in b.body if isinstance(s, StmtAnnAssign)]
    assert "j" in decls and "k" in decls, decls
    (body,) = fors[0].body
    assert isinstance(body, StmtAugAssign), body


def test_for_in_run(comp):
    """A loop in task code maps too (no FW-W-TASK-MAP): the task block's
    body has it, with its bounds."""
    m = ProcMapper(type_fn=_type, fields={"q": 0, "r": 1})
    (b,) = m.map(class_from_typedef(comp, "__top", "FR"))
    assert m.reporter.errors == [] and m.reporter.get_warnings() == [], m.reporter.report()
    loop = b.body[-1]
    f = next(s for s in loop.body if isinstance(s, StmtFor))
    v, a, z, k = _range(f)
    assert (v, _const(a), _const(z), _const(k)) == ("i", 0, 3, 1)


def test_loop_attributes(comp):
    """SV attributes on a loop statement become its IR annotations: name
    and value (1 when none, a string literal as the string)."""
    m = ProcMapper(type_fn=_type, fields={"q": 0, "r": 1})
    (b,) = m.map(class_from_typedef(comp, "__top", "FA"))
    assert m.reporter.errors == [] and m.reporter.get_warnings() == [], m.reporter.report()
    loop = b.body[-1]
    assert [(a.type_qname, a.values["value"]) for a in loop.annotations] == [("fw_ii", 1)]
    f = next(s for s in loop.body if isinstance(s, StmtFor))
    assert [(a.type_qname, a.values["value"]) for a in f.annotations] == [
        ("fw_unroll", 1), ("fw_stage", "c")]
    # statements without attributes have none
    assert all(not s.annotations for s in loop.body if s is not f)


def test_for_other_form(comp):
    """A loop not of the counted form is an error, not a placeholder."""
    m = ProcMapper(type_fn=_type, fields={"n": 0})
    m.map(class_from_typedef(comp, "__top", "FB"))
    errs = [e.message for e in m.reporter.get_errors()]
    assert any("for loop: the condition" in e for e in errs), errs


def test_package_function_and_table(comp):
    """step() calls package function rev: rev is in ``funcs`` with its
    arguments, locals and loop; the table T it reads is in ``consts``; the
    scalar parameter N is its value."""
    m = ProcMapper(type_fn=_type, fields={"a": 0, "o": 1, "n": 2})
    m.map(class_from_typedef(comp, "__top", "FS"))
    assert not m.reporter.has_errors(), m.reporter.report()
    (f,) = m.funcs
    assert f.name == "rev" and [a.arg for a in f.args.args] == ["x"]
    assert f.returns.bits == 4
    loop = next(s for s in f.body if isinstance(s, StmtFor))
    assert _const(loop.iter.args[1]) == 4           # N
    (asg,) = loop.body
    assert isinstance(asg.value.slice.value, ExprRefParam), asg.value.slice
    ret = f.body[-1]
    assert isinstance(ret, StmtReturn) and isinstance(ret.value, ExprConcat), ret
    lo, hi = ret.value.values
    assert isinstance(lo, ExprPartSelect) and (_const(lo.base), lo.width) == (0, 2)
    assert isinstance(hi, ExprPartSelect) and (_const(hi.base), hi.width) == (2, 2)
    (t,) = m.consts
    assert (t.name, t.left, t.right, t.values, t.datatype.bits) == ("T", 0, 3, [3, 2, 1, 0], 2)
