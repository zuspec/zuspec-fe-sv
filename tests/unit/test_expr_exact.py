"""What the IR of an expression must keep, or the mapper refuse: the sign of
a constant or a cast, and which bits a select reads."""
import pyslang
import pytest

from zuspec.fe.sv.config import SVToZuspecConfig
from zuspec.fe.sv.error import ErrorReporter
from zuspec.fe.sv.expr_mapper import ExprMapper
from zuspec.fe.sv.type_mapper import TypeMapper
from zuspec.ir.core import ExprCast, ExprRefLocal

SRC = """module m;
  localparam int P = 5;
  localparam bit [7:0] Q = 8'd200;
  bit [7:0] b; bit signed [7:0] sb;
  bit [15:8] nz; bit [0:7] up; bit [3:0][7:0] md;
  wire [63:0] x = %s;
endmodule"""


def _map(text):
    sm, c = pyslang.SourceManager(), pyslang.ast.Compilation()
    c.addSyntaxTree(pyslang.syntax.SyntaxTree.fromText(SRC % text, sm, "t.sv"))
    assert not [d for d in c.getAllDiagnostics() if d.isError()]
    x = next(m for m in c.getRoot().topInstances[0].body if m.name == "x")
    rep = ErrorReporter()
    em = ExprMapper(SVToZuspecConfig(), rep)
    em.type_fn = TypeMapper(SVToZuspecConfig(), rep).map_type
    return em.map_expression(x.initializer), [e.message for e in rep.errors]


@pytest.mark.parametrize("text, value, width, signed", [
    ("4'sd9", -7, 4, True), ("4'd9", 9, 4, False), ("16", 16, 0, None),
    ("'h10", 16, 0, False), ("P", 5, 32, True), ("Q", 200, 8, False)])
def test_constant_keeps_its_sign(text, value, width, signed):
    e, errs = _map(text)
    assert not errs
    assert (e.value, e.width, e.signed) == (value, width, signed)


@pytest.mark.parametrize("text, signed", [("signed'(b)", True), ("unsigned'(sb)", False)])
def test_sign_cast_is_a_cast(text, signed):
    e, errs = _map(text)
    assert not errs and isinstance(e, ExprCast)
    assert (e.target_type.bits, e.target_type.signed) == (8, signed)


@pytest.mark.parametrize("text", ["signed'(sb)", "const'(sb)"])
def test_cast_that_changes_nothing(text):
    e, errs = _map(text)
    assert not errs and isinstance(e, ExprRefLocal)


@pytest.mark.parametrize("text, widths", [
    ("16'(4'(b))", (16, 4)), ("(4'(b))", (4,)), ("((4'(b))) + b", (4,)), ("16'((4'(b)))", (16, 4)),
    ("16'(signed'(b))", (16, 8)), ("signed'(4'(b))", (4, 4)), ("signed'(6'(4'(b)))", (6, 6, 4))])
def test_cast_in_parentheses_is_a_cast(text, widths):
    """slang gives such a cast the syntax of the parentheses."""
    e, errs = _map(text)
    assert not errs
    e = getattr(e, "lhs", e)
    got = []
    while isinstance(e, ExprCast):
        got.append(e.target_type.bits)
        e = e.value
    assert tuple(got) == widths and isinstance(e, ExprRefLocal)


@pytest.mark.parametrize("text", ["signed'(sb + sb)", "unsigned'(b + b)"])
def test_cast_to_the_sign_it_has_keeps_its_width(text):
    """The carry is lost in the cast, also in a wider expression."""
    e, errs = _map(text)
    assert not errs and isinstance(e, ExprCast) and e.target_type.bits == 8


@pytest.mark.parametrize("text", ["nz[9]", "nz[9:8]", "up[1]", "md[1]", "md[1][2]", "md[2:1]"])
def test_select_the_ir_cannot_say(text):
    e, errs = _map(text)
    assert e is None and "a select of a packed array" in errs[0]


def test_x_in_a_literal():
    e, errs = _map("2'b1x")
    assert e is None and "x or z" in errs[0]
