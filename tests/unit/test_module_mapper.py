"""ModuleMapper: a P-form module (one ``always`` with blocking get/put on
``rv_if`` ports) maps to a component with std get/put port endpoints and a
lowered ``run()`` task block (fw-hdl gpform-frontend-scoping.md §3)."""
import pyslang
import pytest

from zuspec.fe.sv.module_mapper import ModuleMapper
from zuspec.ir.core.data_type import DataTypeInt, DataTypeRef
from zuspec.ir.core.expr import Expr
from zuspec.ir.core.fields import FieldInOut
from zuspec.ir.core.proc_block import ProcKind
from zuspec.ir.core.stmt import Stmt, StmtAssign, StmtExpr, StmtIf, StmtWhile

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


def _compile(src, x=""):
    """The compilation of *src* and the instance ``u`` in its top module."""
    c = pyslang.ast.Compilation()
    c.addSyntaxTree(pyslang.syntax.SyntaxTree.fromText(RV_IF, "rv_if.sv"))
    c.addSyntaxTree(pyslang.syntax.SyntaxTree.fromText(src.replace("{X}", x), "m.sv"))
    errs = [d for d in c.getAllDiagnostics() if d.isError()]
    assert not errs, pyslang.DiagnosticEngine.reportAll(c.sourceManager, errs)
    top = next(t for t in c.getRoot().topInstances if t.name == "top")
    return c, next(m for m in top.body if m.kind == _SK.Instance and m.name == "u")


def _map(src, x=""):
    c, inst = _compile(src, x)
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


# -- source positions ---------------------------------------------------

def _nodes(x):
    if isinstance(x, (list, tuple)):
        for y in x:
            yield from _nodes(y)
    elif hasattr(x, "__dataclass_fields__"):
        if isinstance(x, (Expr, Stmt)):
            yield x
        for f in x.__dataclass_fields__:
            if f != "loc":
                yield from _nodes(getattr(x, f))


def _at(src, text, nth=0):
    """(file, line, column) of *text* in *src*."""
    i = -1
    for _ in range(nth + 1):
        i = src.index(text, i + 1)
    return ("m.sv", src.count("\n", 0, i) + 1, i - src.rfind("\n", 0, i))


def _pos(n):
    return (n.loc.file, n.loc.line, n.loc.pos)


def test_pform_locs():
    src = _wrap(GOOD)
    comp, errs = _map(src)
    assert errs == []
    (blk,) = comp.proc_blocks
    assert all(n.loc is not None for n in _nodes(blk.body))
    assert _pos(blk) == _pos(blk.body[-1]) == _at(src, "always begin")
    loop = blk.body[-1].body
    assert _pos(loop[0]) == _at(src, "desc.get(d)")
    assert _pos(loop[1]) == _at(src, "x = d.a")
    assert _pos(loop[1].value) == _at(src, "d.a;")
    puts = [n for n in _nodes(loop) if isinstance(n, StmtExpr) and _pos(n) == _at(src, "out.put(x)")]
    assert len(puts) == 1
    assert {e.name: _pos(e) for e in comp.api_endpoints}["desc"] == _at(src, "desc, rv_if")


def test_gform_locs():
    src = _wrap(GMOD)
    comp, errs = _gmap(src)
    assert errs == []
    (blk,) = comp.proc_blocks
    assert all(n.loc is not None for n in _nodes([blk.body, blk.reset_body]))
    beat = next(s for s in blk.body
                if isinstance(s, StmtIf) and s.pragmas.get("fw_action") == "beat")
    line = next(i for i, t in enumerate(src.split("\n"), 1) if "begin : beat" in t)
    assert beat.loc.file == "m.sv" and beat.loc.line == line


def test_macro_loc_is_the_use():
    src = _wrap(GOOD.replace("x = x + 8'd1;", "`INC(x)"))
    comp, errs = _map("`define INC(v) v = v + 8'd1;\n" + src)
    assert errs == []
    want = _at("`define INC(v) v = v + 8'd1;\n" + src, "`INC(x)")
    assert any(isinstance(n, StmtAssign) and _pos(n) == want
               for n in _nodes(comp.proc_blocks))


def test_unsupported_construct_names_its_line():
    src = _wrap(GOOD.replace("x = d.a;", "x = d.a;\n    x = {<<{x}};"))
    c, inst = _compile(src)
    mm = ModuleMapper(_type_fn)
    assert mm.map(inst) is None
    e = mm.reporter.errors[0]
    assert (e.file_path, e.line, e.column) == _at(src, "{<<{x}}")
    assert "m.sv:%d:" % e.line in str(e)


FUNCS = '''
module eng (input logic clk, input logic rst, rv_if.cons desc, rv_if.prod out);
  import tp::*;
  localparam logic [7:0] TAB [2] = '{8'd3, 8'd5};
  function automatic logic [7:0] one(logic [7:0] v); return v + 8'd1; endfunction
  function automatic logic [7:0] two(logic [7:0] v, logic k);
    logic [7:0] t;
    t = one(v);
    return one(t) + TAB[k];
  endfunction
  always begin
    desc_t d;
    desc.get(d);
    out.put(two(d.a, d.n[0]));
  end
endmodule
'''


def test_pform_functions():
    src = _wrap(FUNCS)
    comp, errs = _map(src)
    assert errs == []
    assert [f.name for f in comp.proc_funcs] == ["two", "one"]
    assert [a.arg for a in comp.proc_funcs[0].args.args] == ["v", "k"]
    assert _pos(comp.proc_funcs[1]) == _at(src, "one(logic")
    assert all(n.loc is not None for f in comp.proc_funcs for n in _nodes(f.body))
    assert [(c.name, c.values) for c in comp.proc_consts] == [("TAB", [3, 5])]


def test_pform_function_error_names_its_line():
    src = _wrap(FUNCS.replace("t = one(v);", "t = {<<{v}};"))
    c, inst = _compile(src)
    mm = ModuleMapper(_type_fn)
    assert mm.map(inst) is None
    e = mm.reporter.errors[0]
    assert (e.file_path, e.line, e.column) == _at(src, "{<<{v}}")


@pytest.mark.parametrize("old, new, at, text", [
    ("x = d.a;", "do x = x + 8'd1; while (x < d.a);", "do x", "do .. while"),
    ("logic [7:0] x;", "automatic logic [7:0] x = 8'd7;", "x = 8'd7", "'x' is automatic"),
    # 0 again in each pass, not the value of the last one.
    ("logic [7:0] x;", "logic [7:0] x; automatic int k;", "k;", "'k' is automatic"),
    ("x = d.a;", "begin static int k = 3; x = 8'(k); k++; end", "k = 3", "'k' is static"),
])
def test_misread_forms_are_refused(old, new, at, text):
    src = _wrap(GOOD.replace(old, new))
    c, inst = _compile(src)
    mm = ModuleMapper(_type_fn)
    assert mm.map(inst) is None
    (e,) = mm.reporter.errors
    assert text in e.message
    assert (e.file_path, e.line, e.column) == _at(src, at)


def test_locals_with_an_initial_value():
    """Static at the top: set once, before the loop. Automatic further in:
    set where it stands."""
    src = _wrap(GOOD.replace("logic [7:0] x;", "static logic [7:0] x = 8'd7;")
                .replace("x = d.a;", "begin automatic int k = 3; x = 8'(k); end"))
    comp, errs = _map(src)
    assert errs == []
    body = comp.proc_blocks[0].body
    assert body[1].value is not None and isinstance(body[-1], StmtWhile)
    assert any(getattr(getattr(n, "target", None), "name", "") == "k"
               for n in _nodes(body[-1].body))


def test_two_functions_with_one_name_are_refused():
    pkg = "package p2; function automatic logic [7:0] one(logic [7:0] v); return v; endfunction endpackage\n"
    comp, errs = _map(pkg + _wrap(FUNCS.replace("t = one(v);", "t = p2::one(v);")))
    assert comp is None
    assert any("two functions with the name 'one'" in e for e in errs)


WIRES = '''
module eng (input logic clk, input logic rst, rv_if.cons desc, rv_if.prod out);
  import tp::*;
  logic [7:0] x;
  logic [3:0] p, q;
  logic signed [3:0] s;
  wire W = E;
  always_ff @(posedge clk) begin
    if (rst) begin
      x <= 8'd0;
    end else begin
      if (out.room) begin : go
        x <= USE;
        out.load(x);
      end
    end
  end
endmodule
'''


@pytest.mark.parametrize("wire, expr, cast", [
    ("[3:0] w", "p + q", (4, False)),           # no carry, however wide the use is
    ("[7:0] w", "p + q", (8, False)),           # the carry is in w
    ("[7:0] w", "p", (8, False)),
    ("signed [3:0] w", "p", (4, True)),
    ("[3:0] w", "s", (4, False)),
    ("[7:0] w", "s", (8, False)),
    ("[3:0] w", "~p", (4, False)),              # ones above bit 3 in a wider use
    ("[3:0] w", "5", (4, False)),
    ("[3:0] w", "p >> 1", (4, False)),
    ("[7:0] w", "p & q", (8, False)),
    ("[3:0] w", "p", None),                     # nothing to keep: no cast
    ("signed [3:0] w", "s", None),
    ("[3:0] w", "p & q", None),
    ("[3:0] w", "x[0] ? p : (q | 4'd1)", None),
    ("[3:0] w", "x[7:4]", None),
    ("[7:0] w", "{p, q}", None),
    ("w", "p == q && !x[0]", None),
])
def test_gform_wire_keeps_width_and_sign(wire, expr, cast):
    from zuspec.ir.core.expr import ExprBin, ExprCast
    src = WIRES.replace("W =", wire + " =").replace("E;", expr + ";", 1).replace("USE", "x ^ w")
    comp, errs = _gmap(_wrap(src))
    assert errs == []
    (blk,) = comp.proc_blocks
    asg = [s for s in _walk(blk.body, []) if isinstance(s, StmtAssign)
           and isinstance(s.value, ExprBin) and s.value.op.name == "BitXor"]
    v = asg[0].value.rhs
    if cast is None:
        assert not isinstance(v, ExprCast)
    else:
        assert isinstance(v, ExprCast)
        assert (v.target_type.bits, bool(v.target_type.signed)) == cast
        assert v.loc is not None


@pytest.mark.parametrize("dim, size", [("[6]", 6), ("[0:3]", 4), ("[7:0]", 8), ("[1:4]", None), ("[2][3]", None)])
def test_gform_array(dim, size):
    from zuspec.ir.core.data_type import DataTypeArray
    src = WIRES.replace("wire W = E;", f"bit [7:0] mem {dim};").replace("USE", "x")
    assert dim in src
    comp, errs = _gmap(_wrap(src))
    if size is None:
        assert comp is None and errs
        return
    assert errs == []
    (d,) = [s.ir_type for s in comp.proc_blocks[0].body if getattr(getattr(s, "target", None), "name", "") == "mem"]
    assert isinstance(d, DataTypeArray) and d.size == size and d.element_type.bits == 8


@pytest.mark.parametrize("mark, marked", [
    ("", False), ("(* fw_choice *)", True), ("(* keep, fw_choice = 1 *)", True),
    ("(* fw_choice = 0 *)", False), ("(* fw_chioce *)", False)])
def test_gform_choice_mark(mark, marked):
    comp, errs = _gmap(_wrap(GMOD.replace("module eng", mark + " module eng")))
    assert errs == []
    assert comp.proc_blocks[0].pragmas == ({"fw_choice": True} if marked else {})


# -- arrays of channels -------------------------------------------------
ARR = '''
module eng #(parameter int N = 2) (input logic clk, input logic rst, rv_if.cons i [N], rv_if.prod o);
  bit last;
  wire [N-1:0] has;
  for (genvar k = 0; k < N; k++) begin : g
    assign has[k] = i[k].has;
  end
  always_ff @(posedge clk) begin
    if (rst) begin
      last <= 1'b0;
    end else begin
      if (0 < N && i[0 % N].has && o.room) begin : take0
        o.load(i[0 % N].item); i[0 % N].pop(); last <= 1'b0;
      end
      if (1 < N && i[1 % N].has && o.room) begin : take1
        o.load(i[1 % N].item); i[1 % N].pop(); last <= ^has;
      end
      if (2 < N && i[2 % N].has && o.room) begin : take2
        o.load(i[2 % N].item); i[2 % N].pop();
      end
    end
  end
endmodule
module top (input logic clk, rst);
  rv_if #(.T(logic [7:0])) a [DIM] (clk, rst);
  rv_if #(.T(logic [7:0])) o (clk, rst);
  eng #(.N(NN)) u (.clk, .rst, .i(a), .o(o));
endmodule
'''


def _amap(n=2, dim=None, edits=()):
    src = ARR.replace("DIM", dim or str(n)).replace("NN", str(n))
    for old, new in edits:
        assert old in src
        src = src.replace(old, new)
    return _gmap(src)


def _calls_in(x):
    """(endpoint, member) of each use of a channel under *x*, in order."""
    from zuspec.ir.core.expr import ExprCall, ExprHierarchical
    return [(c.func.value.elements[0].name, c.func.attr) for c in _walk(x, [])
            if isinstance(c, ExprCall) and isinstance(getattr(c.func, "value", None), ExprHierarchical)]


@pytest.mark.parametrize("n, dim, port", [
    (1, None, "[N]"), (2, None, "[N]"), (3, None, "[N]"), (2, "5:4", "[N]"), (2, None, "[1:0]")])
def test_gform_channel_array(n, dim, port):
    """An endpoint for each element; an action for each input that is there, on its own channel."""
    comp, errs = _amap(n, dim, [("i [N]", "i " + port)])
    assert errs == []
    names = [f"i[{k}]" for k in range(n)]
    assert sorted(e.name for e in comp.api_endpoints) == [*names, "o"]
    acts = [s for s in comp.proc_blocks[0].body if type(s).__name__ == "StmtIf"]
    assert [a.pragmas["fw_action"] for a in acts] == [f"take{k}" for k in range(n)]
    for k, a in enumerate(acts):
        # the guard has no `k < N` left, only the two channels
        assert sorted(_calls_in(a.test)) == [(names[k], "has"), ("o", "room")]
        assert not [x for x in _walk(a.test, []) if type(x).__name__ == "ExprConstant"]
        used = _calls_in(a.body)
        assert {(names[k], "item"), (names[k], "pop"), ("o", "load")} <= set(used)
        if k != 1:
            assert {c for c, _ in used} == {names[k], "o"}


@pytest.mark.parametrize("port, dim, zero", [
    ("[2]", "[2]", "a[0]"), ("[2]", "[5:4]", "a[5]"), ("[1:0]", "[2]", "a[1]"),
    ("[1:0]", "[5:4]", "a[4]"), ("[0:1]", "[4:5]", "a[4]")])
def test_port_elements_left_to_left(port, dim, zero):
    """The element behind ``i[0]``: the leftmost of the port is the leftmost of the array."""
    from zuspec.fe.sv.module_mapper import port_elements
    c = pyslang.ast.Compilation()
    c.addSyntaxTree(pyslang.syntax.SyntaxTree.fromText(
        RV_G + ARR.replace("i [N]", "i " + port).replace("[DIM]", dim).replace("NN", "2"), "m.sv"))
    top = next(t for t in c.getRoot().topInstances if t.name == "top")
    u = next(m for m in top.body if m.name == "u")
    els = port_elements(u, next(m for m in u.body if m.name == "i"))
    assert [n for n, _ in els] == ["i[0]", "i[1]"]
    assert els[0][1].hierarchicalPath == "top." + zero


def test_gform_bits_of_a_vector():
    """A vector assigned bit by bit is its drivers side by side, the highest bit first."""
    from zuspec.ir.core.expr import ExprConcat
    comp, errs = _amap(3)
    assert errs == []
    act = [s for s in comp.proc_blocks[0].body if type(s).__name__ == "StmtIf"][1]      # `^has`
    (v,) = [x for x in _walk(act, []) if isinstance(x, ExprConcat)]
    assert _calls_in(v.values) == [("i[2]", "has"), ("i[1]", "has"), ("i[0]", "has")]


@pytest.mark.parametrize("edits, text", [
    ([("assign has[k] = i[k].has;", "if (k > 0) assign has[k] = i[k].has;")], "each bit needs one 'assign'"),
    ([("assign has[k] = i[k].has;", "assign has[k] = i[k].has; bit v;")], "a Variable in a generate block"),
    ([("assign has[k] = i[k].has;", "assign has[k] = i[k].has; bit v; always_ff @(posedge clk) v <= 1;")],
     "a ProceduralBlock in a generate block"),
])
def test_gform_array_refused(edits, text):
    _, errs = _amap(2, None, edits)
    assert any(text in e for e in errs), errs


def test_pform_channel_array_is_refused():
    _, errs = _gmap('''
module eng (input logic clk, input logic rst, rv_if.cons i [2], rv_if.prod o);
  always begin
    i[0].pop();
  end
endmodule
module top (input logic clk, rst);
  rv_if #(.T(logic [7:0])) a [2] (clk, rst);
  rv_if #(.T(logic [7:0])) o (clk, rst);
  eng u (.clk, .rst, .i(a), .o(o));
endmodule
''')
    assert any("an array of channels at a P-form module" in e for e in errs), errs


# An object above the module: two of them, found by name.
OBJECT = '''
package mp; typedef enum bit [2:0] {NONE, ONE = 5} mark_t; endpackage
interface board #(parameter int ROOM = 3) (input logic clk);
  typedef enum bit [1:0] {LOW, HIGH} level_t;
  int total;
  bit [7:0] table_ [4];
  tp::desc_t last;
  function automatic void add(input bit [7:0] by, input level_t level);
    total += int'(by);
  endfunction
  function automatic bit [15:0] sum(input tp::desc_t d); return 16'(total); endfunction
  function automatic void mark(input mp::mark_t m); endfunction
  function automatic void say(input string text); endfunction
  function automatic void both(inout int v); v++; endfunction
  task automatic pause(input int n, output bit [31:0] at);
    repeat (n) @(posedge clk);
    at = total;
  endtask
endinterface
module eng (input logic clk, input logic rst, rv_if.cons desc, rv_if.prod out);
  import tp::*;
  function automatic bit more(input bit [7:0] v); return score.total > int'(v); endfunction
  always begin
    desc_t d;
    bit [31:0] t;
    desc.get(d);
    score.add(8'(d.n), score.HIGH);
    score.mark(mp::ONE);
    if (score.total < score.ROOM && more(d.a)) score.pause(2, t);
    d = score.last;
    out.put(8'(score.sum(d)) + d.a);
  end
endmodule
'''


def _object_src(old="", new=""):
    return _wrap(OBJECT.replace(old, new)).replace(
        "  rv_if #(.T(tp::desc_t))", "  board score (.clk(clk));\n  board other (.clk(clk));\n  rv_if #(.T(tp::desc_t))")


def test_pform_shared_object():
    comp, errs = _map(_object_src())
    assert errs == []
    (obj,) = comp.shared_objects
    assert (obj.name, obj.path, obj.api) == ("score", "top.score", "board")
    sig = {m.name: (m.is_task, [(a.arg, a.direction.name, a.datatype) for a in m.args.args],
                    m.returns) for m in obj.methods}
    u8, i32 = DataTypeInt(bits=8, signed=False), DataTypeInt(bits=32, signed=True)
    assert set(sig) == {"add", "mark", "total", "pause", "last", "sum"}
    assert sig["add"][0] is False and sig["add"][1][0] == ("by", "INPUT", u8)
    assert sig["add"][2] is None
    assert sig["total"] == (False, [], i32)
    assert sig["pause"] == (True, [("n", "INPUT", i32),
                                   ("at", "OUTPUT", DataTypeInt(bits=32, signed=False))], None)
    assert sig["sum"][2] == DataTypeInt(bits=16, signed=False)
    calls = [(c.path[0], c.method) for c in comp.proc_blocks[0].port_calls]
    assert calls == [("desc", "get"), ("out", "put")]       # the object is no port
    nodes = list(_nodes(comp.proc_blocks[0].body))
    waits = [n.value.func.attr for n in nodes if type(n).__name__ == "ExprAwait"]
    assert waits == ["get", "pause", "put"]
    consts = [(n.value, n.width) for n in nodes if type(n).__name__ == "ExprConstant"]
    assert (3, 32) in consts and (5, 3) in consts and (1, 2) in consts      # ROOM, ONE, HIGH


@pytest.mark.parametrize("old, new, text", [
    ("d = score.last;", "score.total = 3;", "'total' of 'score' is written"),
    ("d = score.last;", "score.table_[1] = 3;", "'table_' of 'score' is written"),
    ("d = score.last;", "score.total++;", "'total' of 'score' is written"),
    ("score.pause(2, t);", "score.pause(2, score.total);", "'total' of 'score' is written"),
    ("d = score.last;", 'score.say("x");', "'board.say': argument 'text' has the type string"),
    ("d = score.last;", "d.a = score.table_[1];", "'board.table_' has the type"),
    ("d = score.last;", "d.a = c_out.data;", "c_out"),
])
def test_pform_shared_object_refused(old, new, text):
    comp, errs = _map(_object_src(old, new))
    assert comp is None
    assert any(text in e for e in errs), errs


def _inputs(old, new, x, inputs=True):
    c, inst = _compile(_wrap(GOOD.replace("rv_if.prod out);", "rv_if.prod out, input bit [2:0] who, input tp::desc_t d0);")
                             .replace(old, new), extra_ports=", input logic [2:0] w, output logic q"), x)
    mm = ModuleMapper(_type_fn, inputs=inputs)
    return mm.map(inst), [e.message for e in mm.reporter.errors]


def test_pform_plain_inputs():
    """Fields, for a caller that asks for them; no variables of the process."""
    x = ", .who(3'd5), .d0('0)"
    comp, errs = _inputs("x = d.a;", "x = d.a + 8'(who) + d0.a;", x)
    assert errs == []
    assert [(type(f), f.name, f.is_out) for f in comp.fields] == \
        [(FieldInOut, "who", False), (FieldInOut, "d0", False)]
    assert comp.fields[0].datatype == DataTypeInt(bits=3, signed=False)
    assert isinstance(comp.fields[1].datatype, DataTypeRef)
    names = {n.name for n in _nodes(comp.proc_blocks[0].body) if type(n).__name__ == "ExprRefLocal"}
    assert {"who", "d0"} <= names
    assert len(comp.proc_blocks[0].body) == 3       # no declaration for them
    _, errs = _inputs("x = d.a;", "x = d.a;", x, inputs=False)
    assert sum("pin port other than clk/rst" in e for e in errs) == 2


@pytest.mark.parametrize("simulation, text, ok", [
    (True, 'initial if ($bits(tp::desc_t) != 7) $fatal(1, "%m: width");', True),
    (True, "bit [7:0] y; initial y = 8'd3;", False),             # a start value would be lost
    (True, "bit [7:0] y; initial y++;", False),
    (True, 'initial begin @(posedge clk); $display("late"); end', False),
    (True, 'final $display("end");', False),
    (False, 'initial if ($bits(tp::desc_t) != 7) $fatal(1, "%m: width");', False),
])
def test_initial_check_left_out(simulation, text, ok):
    """For simulation, an `initial` that only checks is not part of the process."""
    c, inst = _compile(_wrap(GOOD.replace("endmodule", text + "\nendmodule")))
    mm = ModuleMapper(_type_fn, simulation=simulation)
    comp = mm.map(inst)
    errs = [e.message for e in mm.reporter.errors]
    if ok:
        assert errs == [] and len(comp.proc_blocks) == 1
    else:
        assert any("one sequential always process" in e for e in errs), errs


def test_pform_other_pins_refused():
    _, errs = _inputs("input bit [2:0] who", "output bit [2:0] who", ", .who(), .d0('0)")
    assert any("eng.who" in e and "pin port" in e for e in errs), errs


def test_gform_plain_input_refused():
    c = pyslang.ast.Compilation()
    c.addSyntaxTree(pyslang.syntax.SyntaxTree.fromText(
        "module top (input logic clk, rst); eng u (.clk, .rst, .who(1'b1)); endmodule\n"
        "module eng (input logic clk, input logic rst, input bit who);\n"
        "bit n; always_ff @(posedge clk) if (rst) n <= 0; else begin if (who) begin : a n <= 1; end end\nendmodule"))
    top = next(t for t in c.getRoot().topInstances)
    mm = ModuleMapper(_type_fn, inputs=True)
    mm.map(next(m for m in top.body if m.kind == _SK.Instance))
    assert any("eng.who" in e.message for e in mm.reporter.errors)


@pytest.mark.parametrize("expr", ["signed'(desc.item.a[3:0])", "signed'((desc.item.a))", "desc.item.a[3:0]"])
def test_gform_item_in_a_cast(expr):
    """The receiver of an item that is selected inside parentheses."""
    src = GFORM_CAST.replace("@E@", expr)
    c = pyslang.ast.Compilation()
    c.addSyntaxTree(pyslang.syntax.SyntaxTree.fromText(src, "m.sv"))
    errs = [d for d in c.getAllDiagnostics() if d.isError()]
    assert not errs, pyslang.DiagnosticEngine.reportAll(c.sourceManager, errs)
    u = next(m for m in c.getRoot().topInstances[0].body if m.kind == _SK.Instance and m.name == "u")
    mm = ModuleMapper(_type_fn)
    comp = mm.map(u)
    assert comp is not None, [e.message for e in mm.reporter.errors]
    assert ("desc", "item") in [(c.path[0], c.method) for c in comp.proc_blocks[0].port_calls]


GFORM_CAST = """
interface rv_if #(type T = logic) (input logic clk, input logic rst);
  T data, item; logic valid, ready, has, room;
  function automatic void load(input T d); endfunction
  function automatic void pop(); endfunction
  modport cons (input valid, data, output ready, input has, input item, import pop);
  modport prod (output valid, data, input ready, input room, import load);
endinterface
package tp; typedef struct packed { logic [7:0] a; } desc_t; endpackage
module eng (input logic clk, input logic rst, rv_if.cons desc, rv_if.prod out);
  always_ff @(posedge clk) if (rst) begin end else begin
    if (desc.has && out.room) begin : go out.load(8'(@E@)); desc.pop(); end
  end
endmodule
module top (input logic clk, rst);
  rv_if #(.T(tp::desc_t)) a (.*); rv_if #(.T(logic [7:0])) b (.*);
  eng u (.clk, .rst, .desc(a), .out(b));
endmodule
"""
