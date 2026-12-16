"""ModuleMapper: a P-form module (one ``always`` with blocking get/put on
``rv_if`` ports) maps to a component with std get/put port endpoints and a
lowered ``run()`` task block (fw-hdl gpform-frontend-scoping.md §3)."""
import pyslang
import pytest

from zuspec.fe.sv.module_mapper import ModuleMapper
from zuspec.ir.core.data_type import DataTypeInt, DataTypeRef
from zuspec.ir.core.proc_block import ProcKind
from zuspec.ir.core.stmt import StmtWhile

_SK = pyslang.ast.SymbolKind

RV_IF = '''
interface rv_if #(type T = logic) (input logic clk, input logic rst);
  logic valid, ready;
  T     data;
  task automatic get(output T d);
    ready <= 1'b1;
    do @(posedge clk); while (!valid);
    d = data;
    ready <= 1'b0;
  endtask
  task automatic put(input T d);
    data <= d; valid <= 1'b1;
    do @(posedge clk); while (!ready);
    valid <= 1'b0;
  endtask
  modport cons (input clk, rst, valid, data, output ready, import get);
  modport prod (input clk, rst, ready, output valid, data, import put);
endinterface
package tp;
  typedef struct packed { logic [7:0] a; logic [3:0] n; } desc_t;
endpackage
'''

GOOD = '''
module eng (input logic clk, input logic rst, rv_if.cons desc, rv_if.prod out);
  import tp::*;
  always begin
    desc_t d;
    logic [7:0] x;
    desc.get(d);
    x = d.a;
    for (int i = 0; i < 4; i++) begin
      if (i < d.n) begin
        out.put(x);
        x = x + 8'd1;
      end
    end
  end
endmodule
'''


def _wrap(mod_src, mod="eng", extra_ports=""):
    return mod_src + f'''
module top (input logic clk, input logic rst{extra_ports});
  rv_if #(.T(tp::desc_t)) c_desc (.clk(clk), .rst(rst));
  rv_if #(.T(logic [7:0])) c_out (.clk(clk), .rst(rst));
  {mod} u (.clk(clk), .rst(rst), .desc(c_desc.cons), .out(c_out.prod){{X}});
endmodule
'''


def _type_fn(t):
    """Packed structs by name, other integral types as ints."""
    if t.canonicalType.kind == _SK.PackedStructType:
        return DataTypeRef(ref_name=str(t))
    return DataTypeInt(bits=t.bitWidth, signed=t.isSigned)


def _map(src, x=""):
    c = pyslang.ast.Compilation()
    c.addSyntaxTree(pyslang.syntax.SyntaxTree.fromText(RV_IF, "rv_if.sv"))
    c.addSyntaxTree(pyslang.syntax.SyntaxTree.fromText(src.replace("{X}", x), "m.sv"))
    errs = [d for d in c.getAllDiagnostics() if d.isError()]
    assert not errs, pyslang.DiagnosticEngine.reportAll(c.sourceManager, errs)
    top = next(t for t in c.getRoot().topInstances if t.name == "top")
    inst = next(m for m in top.body if m.kind == _SK.Instance and m.name == "u")
    mm = ModuleMapper(_type_fn)
    return mm.map(inst), [e.message for e in mm.reporter.errors]


def test_pform_endpoints_and_run():
    comp, errs = _map(_wrap(GOOD))
    assert errs == []
    assert comp.name == "eng"
    assert comp.fields == []
    eps = {e.name: e for e in comp.api_endpoints}
    assert set(eps) == {"desc", "out"}
    assert eps["desc"].kind == "port" and eps["desc"].api == "fw_get_if"
    assert eps["out"].api == "fw_put_if"
    assert all(e.api_scope == "fw_hdl_std_pkg" for e in eps.values())
    t = eps["desc"].api_params["T"]
    assert isinstance(t, DataTypeRef) and t.ref_name.endswith("desc_t")
    assert eps["out"].api_params["T"] == DataTypeInt(bits=8, signed=False)
    (blk,) = comp.proc_blocks
    assert blk.name == "run" and blk.kind == ProcKind.TASK and blk.lower
    assert [(p.path, p.method) for p in blk.port_calls] == \
        [(["desc"], "get"), (["out"], "put")]
    assert len(blk.body) == 3            # two leading decls, then forever
    assert isinstance(blk.body[-1], StmtWhile)


def test_two_always_is_error():
    src = GOOD.replace("endmodule", "  always begin tp::desc_t d2; desc.get(d2); end\nendmodule")
    comp, errs = _map(_wrap(src))
    assert comp is None
    assert any("FW-E-PFORM" in e for e in errs)


def test_timed_always_is_error():
    src = GOOD.replace("always begin", "always @(posedge clk) begin", 1)
    comp, errs = _map(_wrap(src))
    assert comp is None
    assert any("timed always" in e for e in errs)


def test_pin_port_is_error():
    src = GOOD.replace("rv_if.prod out);", "rv_if.prod out, output logic busy);")
    comp, errs = _map(_wrap(src, extra_ports=", output logic busy"), x=", .busy(busy)")
    assert any("pin port other than clk/rst" in e for e in errs)


# --- G-form: guarded actions in one always_ff on the non-blocking API ---

RV_G = '''
interface rv_if #(type T = logic) (input logic clk, input logic rst);
  logic valid, ready;
  T     data;
  wire  has = valid;
  wire  room = !valid;
  T     item;
  assign item = data;
  function automatic void load(input T d); data = d; endfunction
  function automatic void pop(); ready = 1'b1; endfunction
  modport cons (input valid, data, output ready, input has, input item, import pop);
  modport prod (output valid, data, input ready, input room, import load);
endinterface
package tp;
  typedef struct packed { logic [7:0] a; logic [3:0] n; } desc_t;
endpackage
'''

GMOD = '''
module eng (input logic clk, input logic rst, rv_if.cons desc, rv_if.prod out);
  import tp::*;
  logic       busy;
  logic [7:0] x;
  logic [3:0] left;
  logic [3:0] n;
  assign n = desc.item.n;
  wire last = left == 4'd1;
  function automatic logic [7:0] inc(input logic [7:0] v);
    return v + 8'd1;
  endfunction
  always_ff @(posedge clk) begin
    if (rst) begin
      busy <= 1'b0;
    end else begin
      if (!busy && desc.has) begin : start
        desc_t d;
        d = '{a: desc.item.a, n: n};
        x <= d.a; left <= d.n; busy <= 1'b1;
        desc.pop();
      end
      if (busy && out.room) begin : beat
        out.load(x);
        x <= inc(x); left <= left - 4'd1;
        if (last) busy <= 1'b0;
      end
    end
  end
endmodule
'''


def _gmap(src):
    c = pyslang.ast.Compilation()
    c.addSyntaxTree(pyslang.syntax.SyntaxTree.fromText(RV_G, "rv_if.sv"))
    c.addSyntaxTree(pyslang.syntax.SyntaxTree.fromText(src.replace("{X}", ""), "m.sv"))
    errs = [d for d in c.getAllDiagnostics() if d.isError()]
    assert not errs, pyslang.DiagnosticEngine.reportAll(c.sourceManager, errs)
    top = next(t for t in c.getRoot().topInstances if t.name == "top")
    inst = next(m for m in top.body if m.kind == _SK.Instance and m.name == "u")
    mm = ModuleMapper(_type_fn)
    return mm.map(inst), [e.message for e in mm.reporter.errors]


def _walk(x, out):
    """All IR nodes under *x* (dataclass fields, lists)."""
    if isinstance(x, list):
        for y in x:
            _walk(y, out)
    elif hasattr(x, "__dataclass_fields__"):
        out.append(x)
        for f in x.__dataclass_fields__:
            _walk(getattr(x, f), out)
    return out


def test_gform_actions():
    from zuspec.ir.core.stmt import StmtIf, StmtAssign
    comp, errs = _gmap(_wrap(GMOD))
    assert errs == []
    eps = {e.name: e.api for e in comp.api_endpoints}
    assert eps == {"desc": "fw_get_if", "out": "fw_put_if"}
    assert [f.name for f in comp.proc_funcs] == ["inc"]
    (blk,) = comp.proc_blocks
    assert blk.name == "actions" and blk.kind == ProcKind.STEP
    acts = [s for s in blk.body if isinstance(s, StmtIf)]
    assert [a.pragmas["fw_action"] for a in acts] == ["start", "beat"]
    assert len(blk.reset_body) == 1
    assert {(p.path[0], p.method) for p in blk.port_calls} == \
        {("desc", "has"), ("desc", "item"), ("desc", "pop"), ("out", "room"), ("out", "load")}
    asg = [s for s in _walk(acts, []) if isinstance(s, StmtAssign)]
    nb = [bool(s.pragmas.get("nonblocking")) for s in asg]
    assert True in nb and False in nb       # `d = '{..}` blocking, state `<=` not
    names = {getattr(n, "name", None) for n in _walk(blk.body, [])}
    assert "last" not in names                        # wire substituted
    from zuspec.ir.core.stmt import StmtAnnAssign
    state = [str(_walk(s.target, [])) for s in blk.body if isinstance(s, StmtAnnAssign)]
    assert len(state) == 3 and not any("'n'" in t or "'last'" in t for t in state)


def test_gform_unnamed_action_is_error():
    src = GMOD.replace("begin : beat", "begin")
    comp, errs = _gmap(_wrap(src))
    assert comp is None
    assert any("guarded action" in e for e in errs)


def test_gform_rst_in_action_is_error():
    src = GMOD.replace("if (last) busy", "if (last || rst) busy")
    comp, errs = _gmap(_wrap(src))
    assert comp is None
    assert any("rst read" in e for e in errs)
