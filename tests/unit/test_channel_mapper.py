"""ChannelMapper: the rv_if channels of an elaborated top, with their ends
and what they hold, or a refusal that names the place."""
import pyslang
import pytest

from zuspec.fe.sv.channel_mapper import ChannelMapper
from zuspec.ir.core.data_type import DataTypeInt

LIB = '''
interface rv_if #(type T = logic, int unsigned BUF = 1, bit PUT_TASK = 1, bit GET_TASK = 1)
    (input logic clk, input logic rst);
  bit valid, ready;   // the pins are logic: a conversion in each assign
  T data;
  modport prod (output valid, data, input ready);
  modport cons (input valid, data, output ready);
endinterface
module rv_slot #(type T = logic) (input logic clk, input logic rst, rv_if.cons i, rv_if.prod o);
  assign i.ready = o.ready; assign o.valid = i.valid; assign o.data = i.data;
endmodule
module wrap (input logic clk, input logic rst, rv_if.cons i, rv_if.prod o);
  rv_slot #(byte) u (.*);
endmodule
module eng (input logic clk, input logic rst, rv_if.cons x, rv_if.prod y);
  always_ff @(posedge clk) begin end
endmodule
module src (input logic clk, input logic rst, rv_if.prod y);
  always_ff @(posedge clk) begin end
endmodule
module deep (input logic clk, input logic rst, rv_if.cons x);
  rv_if #(byte) z (clk, rst);
  eng e (.clk, .rst, .x(x), .y(z));
endmodule
'''
PINS = '''
  assign i.valid = i_v; assign i.data = i_d; assign i_r = i.ready;
  assign o_v = o.valid; assign o_d = o.data; assign o.ready = o_r;
'''


def _map(body, pins=PINS):
    """(channels by name, reporter) of a top with input pins ``i_*`` and
    output pins ``o_*``. The rv_ifs of *body* are declared first."""
    items = [x.strip() + ";\n" for x in body.split(";") if x.strip()]
    body = "".join(sorted(items, key=lambda x: not x.startswith("rv_if")))
    text = LIB + ('module top (input logic clk, rst, i_v, o_r, input byte i_d,\n'
                  '  output logic i_r, o_v, output byte o_d);\n' + body + pins + 'endmodule\n')
    c = pyslang.ast.Compilation()
    c.addSyntaxTree(pyslang.syntax.SyntaxTree.fromText(
        text, pyslang.SourceManager(), "t.sv", "t.sv"))
    assert not [str(d.code) for d in c.getAllDiagnostics() if d.isError()]
    m = ChannelMapper(lambda t: DataTypeInt(bits=t.bitWidth, signed=t.isSigned))
    top = next(t for t in c.getRoot().topInstances if t.name == "top")
    r = m.map(top)
    return (None if r is None else {ch.name: ch for ch in r}), m.reporter, text


IO = '''
  rv_if #(.T(byte), .BUF(2), .PUT_TASK(0)) i (clk, rst);
  rv_if #(.T(byte), .BUF(4), .GET_TASK(0)) o (clk, rst);
'''
TWO = IO + '''
  eng a (.clk, .rst, .x(i), .y(%s));
  eng b (.clk, .rst, .x(%s), .y(o));
'''


def test_pins_and_a_direct_channel():
    ch, rep, _ = _map(TWO % ("m", "m") + "rv_if #(.T(byte), .BUF(8)) m (clk, rst);")
    assert not rep.errors
    assert {n: (c.put_buf, c.slots, c.get_buf, c.capacity) for n, c in ch.items()} == {
        "i": (0, 0, 2, 2), "o": (4, 0, 0, 4), "m": (8, 0, 8, 16)}
    assert ch["i"].producer.pins == {"valid": "i_v", "ready": "i_r", "data": "i_d"}
    assert (ch["i"].consumer.inst, ch["i"].consumer.port) == ("a", "x")
    assert ch["o"].consumer.pins == {"valid": "o_v", "ready": "o_r", "data": "o_d"}
    assert ch["m"].producer.inst == "a" and ch["m"].consumer.inst == "b"
    assert ch["m"].item_type == DataTypeInt(bits=8, signed=True)
    assert ch["m"].loc.file == "t.sv"


def test_a_row_of_slots_is_one_channel():
    """Both a slot and a module around one; each end has its own rv_if's BUF."""
    ch, rep, _ = _map(TWO % ("p", "r") + '''
      rv_if #(.T(byte), .BUF(1), .GET_TASK(0)) p (clk, rst);
      rv_if #(.T(byte), .BUF(1), .PUT_TASK(0), .GET_TASK(0)) q (clk, rst);
      rv_if #(.T(byte), .BUF(4), .PUT_TASK(0)) r (clk, rst);
      rv_slot #(byte) s0 (.clk, .rst, .i(p), .o(q));
      wrap s1 (.clk, .rst, .i(q), .o(r));
    ''')
    assert not rep.errors
    assert set(ch) == {"i", "o", "p"}
    p = ch["p"]
    assert (p.put_buf, p.slots, p.get_buf, p.capacity) == (1, 2, 4, 7)
    assert (p.producer.inst, p.consumer.inst) == ("a", "b")


def test_unbuffered():
    ch, rep, _ = _map(TWO % ("m", "m") + "rv_if #(.T(byte), .BUF(0)) m (clk, rst);")
    assert not rep.errors and ch["m"].capacity == 0


M = "rv_if #(.T(byte)) m (clk, rst); "


@pytest.mark.parametrize("body,pins,at,msg", [
    (TWO % ("m", "m") + M + "src c (.clk, .rst, .y(m));", PINS, "m", "2 producers: a.y, c.y"),
    (IO + "eng a (.clk, .rst, .x(i), .y(o)); " + M, PINS, "m", "no producer"),
    (TWO % ("m", "m") + M, PINS.replace("= i_v", "= i_v & i_d[0]"), "i",
     "no pin assigned by name to its valid"),
    (TWO % ("m", "m") + "rv_if #(.T(byte), .GET_TASK(0)) m (clk, rst);", PINS, "m",
     "GET_TASK is 0, but its consumer is an engine"),
    (TWO.replace(".BUF(2), .PUT_TASK(0)", ".BUF(2)") % ("m", "m") + M, PINS, "i",
     "PUT_TASK is 1, but its producer is at the pins"),
    (TWO % ("p", "r") + '''rv_if #(.T(byte)) p (clk, rst);
      rv_if #(.T(byte), .PUT_TASK(0)) r (clk, rst);
      rv_slot #(byte) s0 (.clk, .rst, .i(p), .o(r));''', PINS, "p",
     "GET_TASK is 1, but its consumer is a slot"),
    (TWO % ("p", "r") + '''rv_if #(.T(byte), .GET_TASK(0)) p (clk, rst);
      rv_if #(.T(logic [3:0]), .PUT_TASK(0)) r (clk, rst);
      rv_slot #(byte) s0 (.clk, .rst, .i(p), .o(r));''', PINS, "r", "on the other side of a slot"),
    (TWO % ("m", "m") + M + '''rv_if #(.T(byte), .PUT_TASK(0), .GET_TASK(0)) p (clk, rst);
      rv_if #(.T(byte), .PUT_TASK(0), .GET_TASK(0)) q (clk, rst);
      rv_slot #(byte) s0 (.clk, .rst, .i(p), .o(q));
      rv_slot #(byte) s1 (.clk, .rst, .i(q), .o(p));''', PINS, "p", "a ring of slots"),
    (TWO % ("m", "m") + M + "rv_if #(.T(byte)) v [2] (clk, rst);", PINS, "v", "instance array"),
    (IO + "eng a (.clk, .rst, .x(i), .y(m)); " + M + "deep d (.clk, .rst, .x(m)); "
     "src c (.clk, .rst, .y(o));", PINS, "d", "neither an engine nor a slot"),
])
def test_refused_with_its_position(body, pins, at, msg):
    ch, rep, text = _map(body, pins)
    assert ch is None
    e = next(e for e in rep.errors if msg in e.message)
    assert e.message.startswith(f"top.{at}: ")
    assert e.file_path == "t.sv"
    line = text.splitlines()[e.line - 1]
    assert line[e.column - 1:].startswith(at)


def test_an_rv_if_that_does_not_say_what_it_holds():
    c = pyslang.ast.Compilation()
    c.addSyntaxTree(pyslang.syntax.SyntaxTree.fromText(
        "interface rv_if #(type T = logic)(input logic clk); logic valid; endinterface\n"
        "module top(input logic clk); rv_if x (clk); endmodule"))
    m = ChannelMapper(lambda t: None)
    assert m.map(c.getRoot().topInstances[0]) is None
    assert "without BUF, PUT_TASK, GET_TASK" in m.reporter.errors[0].message
