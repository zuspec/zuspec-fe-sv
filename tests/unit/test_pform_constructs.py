"""P-form constructs used by fw-verilog-axi's spec engines (rd_addr,
rd_data, wr_eng, wr_sts): ``'0``/``'1``, unary reductions, a typedef
alias, module-level state variables, and a port call after a comment
(fw-hdl gpform-frontend-scoping.md, step 8.2)."""
import dataclasses as dc

from zuspec.ir.core.data_type import DataTypeInt
from zuspec.ir.core.expr import ExprConstant, ExprUnary, UnaryOp
from zuspec.ir.core.stmt import StmtAnnAssign, StmtWhile

from .test_module_mapper import _map, _wrap

ENG = '''
package tq;
  typedef logic [7:0] byte_t;
endpackage
module eng (input logic clk, input logic rst, rv_if.cons desc, rv_if.prod out);
  import tp::*;
  import tq::*;
  STATE
  always begin
    desc_t d;
    byte_t x;
    logic  r;
    desc.get(d);
    BODY
  end
endmodule
'''


def _eng(body, state=""):
    comp, errs = _map(_wrap(ENG.replace("BODY", body).replace("STATE", state)))
    assert errs == [] and comp is not None, errs
    (blk,) = comp.proc_blocks
    return blk


def _nodes(n, out=None):
    """Every IR node under *n*, depth first."""
    out = [] if out is None else out
    if isinstance(n, list):
        for v in n:
            _nodes(v, out)
    elif dc.is_dataclass(n):
        out.append(n)
        for f in dc.fields(n):
            _nodes(getattr(n, f.name), out)
    return out


def _consts(blk):
    return [(n.value, n.width) for n in _nodes(blk.body)
            if isinstance(n, ExprConstant) and n.width]


def test_unbased_literals_take_context_width():
    blk = _eng("x = '1; d.n = '0; out.put(x & '1);")
    c = _consts(blk)
    assert (255, 8) in c                 # x = '1
    assert (0, 4) in c                   # d.n = '0 (desc_t.n is 4 bits)
    assert c.count((255, 8)) == 2        # x & '1


def test_reductions():
    blk = _eng("r = &x; r = |x; r = ^x; r = ~&x; r = ~|x; r = ~^x;")
    un = [n for n in _nodes(blk.body) if isinstance(n, ExprUnary)]
    ops = [n.op for n in un]
    for op in (UnaryOp.AndReduce, UnaryOp.OrReduce, UnaryOp.XorReduce):
        assert ops.count(op) == 2        # plain and inverted
    inv = [n for n in un if n.op == UnaryOp.Not]
    assert sorted(n.operand.op.name for n in inv) == \
        ["AndReduce", "OrReduce", "XorReduce"]


def test_typedef_alias_local():
    blk = _eng("x = d.a; out.put(x);")
    # byte_t is tq's alias of logic [7:0]: the local is an 8-bit int.
    decls = {s.target.name: s for s in blk.body if isinstance(s, StmtAnnAssign)}
    assert decls["x"].ir_type == DataTypeInt(bits=8, signed=False)


def test_module_level_state_kept_across_iterations():
    # wr_sts: ``bit [1:0] bresp = 2'b00;`` at module level, read and
    # written by the process: declared once, before run()'s loop.
    blk = _eng("if (d.n == 0) st = 2'b00; else st = st + 2'b01;",
               state="bit [1:0] st = 2'b00;")
    first = blk.body[0]
    assert isinstance(first, StmtAnnAssign)
    assert first.target.name == "st"
    assert first.ir_type == DataTypeInt(bits=2, signed=False)
    assert first.value.value == 0
    assert isinstance(blk.body[-1], StmtWhile)
    loop_decls = [s for s in _nodes(blk.body[-1].body) if isinstance(s, StmtAnnAssign)
                  and s.target.name == "st"]
    assert loop_decls == []


def test_port_call_after_comment():
    # wr_eng: a comment on the line before ``axis.get(x)``.
    blk = _eng("while (d.n != 0) begin   // drain\n      out.put(d.a);\n"
               "      d.n = d.n - 4'd1;\n    end")
    assert [(p.path, p.method) for p in blk.port_calls] == \
        [(["desc"], "get"), (["out"], "put")]
