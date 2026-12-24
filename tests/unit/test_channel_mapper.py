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
module one (input logic clk, input logic rst, rv_if.cons x, rv_if.prod y);
  eng e (.*);
endmodule
module deep (input logic clk, input logic rst, rv_if.cons x, rv_if.prod y);
  rv_if #(.T(byte), .BUF(3)) z (clk, rst);
  one a (.clk, .rst, .x(x), .y(z));
  eng b (.clk, .rst, .x(z), .y(y));
endmodule
module split (input logic clk, input logic rst, rv_if.cons x, rv_if.prod y [2]);
  always_ff @(posedge clk) begin end
endmodule
module join2 (input logic clk, input logic rst, rv_if.cons x [2], rv_if.prod y);
  always_ff @(posedge clk) begin end
endmodule
module level (input logic clk, input logic rst, rv_if.cons x [2], rv_if.prod y);
  join2 e (.*);
endmodule
module down (input logic clk, input logic rst, rv_if.cons x [8:7], rv_if.prod y);
  join2 e (.*);
endmodule
module sink (input logic clk, input logic rst, rv_if.cons x);
  always_ff @(posedge clk) begin end
endmodule
module busy (input logic clk, input logic rst, rv_if.cons x, rv_if.prod y);
  eng e (.*);
  logic n; always_ff @(posedge clk) n <= x.valid;
endmodule
module gated (input logic clk, input logic rst, rv_if.cons x, rv_if.prod y);
  eng e (.clk, .rst(rst | x.valid), .x(x), .y(y));
endmodule
'''
PINS = '''
  assign i.valid = i_v; assign i.data = i_d; assign i_r = i.ready;
  assign o_v = o.valid; assign o_d = o.data; assign o.ready = o_r;
'''


def _map(body, pins=PINS, raw=False, simulation=False, lib=LIB):
    """(channels by name, reporter) of a top with input pins ``i_*`` and
    output pins ``o_*``. The rv_ifs of *body* are declared first, unless it is *raw*."""
    if not raw:
        items = [x.strip() + ";\n" for x in body.split(";") if x.strip()]
        body = "".join(sorted(items, key=lambda x: not x.startswith("rv_if")))
    text = lib + ('module top (input logic clk, rst, i_v, o_r, input byte i_d,\n'
                  '  output logic i_r, o_v, output byte o_d);\n' + body + pins + 'endmodule\n')
    c = pyslang.ast.Compilation()
    c.addSyntaxTree(pyslang.syntax.SyntaxTree.fromText(
        text, pyslang.SourceManager(), "t.sv", "t.sv"))
    assert not [str(d.code) for d in c.getAllDiagnostics() if d.isError()]
    m = ChannelMapper(lambda t: DataTypeInt(bits=t.bitWidth, signed=t.isSigned), simulation=simulation)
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
    (TWO % ("m", "m") + M + "rv_if #(.T(byte)) v [2] (clk, rst);", PINS, "v[0]", "no producer"),
    (IO + "busy d (.clk, .rst, .x(i), .y(o));", PINS, "d", "module busy is neither an engine nor a slot"),
    (IO + "gated d (.clk, .rst, .x(i), .y(o));", PINS, "d.e", "port rst is not connected to a plain"),
    (IO + "deep d (.clk, .rst, .x(i), .y(o)); src c (.clk, .rst, .y(o));", PINS, "o",
     "2 producers: d.b.y, c.y"),
])
def test_refused_with_its_position(body, pins, at, msg):
    ch, rep, text = _map(body, pins)
    assert ch is None
    e = next(e for e in rep.errors if msg in e.message)
    assert e.message.startswith(f"top.{at}: ")
    assert e.file_path == "t.sv"
    line = text.splitlines()[e.line - 1]
    assert line[e.column - 1:].startswith(at.split(".")[-1].split("[")[0])


def _ends(ch):
    return {n: (c.producer.inst, c.consumer.inst, c.capacity) for n, c in ch.items()}


def test_levels_leave_only_their_names():
    """An end is the engine inside, through any number of ports."""
    ch, rep, _ = _map(IO + "deep d (.clk, .rst, .x(i), .y(o));")
    assert not rep.errors
    assert _ends(ch) == {"i": (None, "d.a.e", 2), "o": ("d.b", None, 4), "d.z": ("d.a.e", "d.b", 6)}


def test_arrays_and_generate_blocks():
    """The index is in the name, also with a range that goes down or is not from 0, and a slice
    connects from the left."""
    ch, rep, _ = _map("""
      rv_if #(.T(byte), .PUT_TASK(0)) i (clk, rst);
      rv_if #(.T(byte), .GET_TASK(0)) o (clk, rst);
      rv_if #(.T(byte)) v [4:1] (clk, rst);
      eng a (.clk, .rst, .x(i), .y(v[4]));
      eng w [2] (.clk, .rst, .x(v[4:3]), .y(v[3:2]));
      for (genvar k = 0; k < 2; k++) begin : g
        if (k == 0) begin : h deep d (.clk, .rst, .x(v[2]), .y(v[1])); end
        else begin : h eng d (.clk, .rst, .x(v[1]), .y(o)); end
      end
    """, raw=True)
    assert not rep.errors
    assert _ends(ch) == {
        "i": (None, "a", 1), "o": ("g[1].h.d", None, 1), "v[4]": ("a", "w[0]", 2),
        "v[3]": ("w[0]", "w[1]", 2), "v[2]": ("w[1]", "g[0].h.d.a.e", 2),
        "v[1]": ("g[0].h.d.b", "g[1].h.d", 2), "g[0].h.d.z": ("g[0].h.d.a.e", "g[0].h.d.b", 6)}


@pytest.mark.parametrize("dim, conn, left, right, rest", [
    ("[2]", "v", "v[0]", "v[1]", ()), ("[3:2]", "v", "v[3]", "v[2]", ()),
    ("[4]", "v[1:2]", "v[1]", "v[2]", (0, 3)), ("[4:1]", "v[3:2]", "v[3]", "v[2]", (1, 4))])
@pytest.mark.parametrize("level", ["level", "down"])
def test_an_array_port(dim, conn, left, right, rest, level):
    """An end at an array port names its element; elements connect from the left, also through a level."""
    rest = " ".join(f"src p{k} (.clk, .rst, .y(v[{k}])); sink q{k} (.clk, .rst, .x(v[{k}]));" for k in rest)
    ch, rep, _ = _map(f"""
      rv_if #(.T(byte), .PUT_TASK(0)) i (clk, rst);
      rv_if #(.T(byte), .GET_TASK(0)) o (clk, rst);
      rv_if #(.T(byte)) v {dim} (clk, rst);
      split s (.clk, .rst, .x(i), .y({conn}));
      {level} j (.clk, .rst, .x({conn}), .y(o));
      {rest}
    """, raw=True)
    assert not rep.errors, [e.message for e in rep.errors]
    ends = {n: (c.producer.inst, c.producer.port, c.consumer.inst, c.consumer.port) for n, c in ch.items()}
    assert ends[left] == ("s", "y[0]", "j.e", "x[0]")
    assert ends[right] == ("s", "y[1]", "j.e", "x[1]")


def test_pins_at_an_element_of_an_array():
    ch, rep, _ = _map("rv_if #(.T(byte), .PUT_TASK(0), .GET_TASK(1)) v [1] (clk, rst);"
                      "rv_if #(.T(byte), .GET_TASK(0)) o (clk, rst); eng a (.clk, .rst, .x(v[0]), .y(o));",
                      PINS.replace("i.", "v[0]."))
    assert not rep.errors
    assert ch["v[0]"].producer.pins == {"valid": "i_v", "ready": "i_r", "data": "i_d"}


def test_an_rv_if_that_does_not_say_what_it_holds():
    c = pyslang.ast.Compilation()
    c.addSyntaxTree(pyslang.syntax.SyntaxTree.fromText(
        "interface rv_if #(type T = logic)(input logic clk); logic valid; endinterface\n"
        "module top(input logic clk); rv_if x (clk); endmodule"))
    m = ChannelMapper(lambda t: None)
    assert m.map(c.getRoot().topInstances[0]) is None
    assert "without BUF, PUT_TASK, GET_TASK" in m.reporter.errors[0].message


def _from_libraries(tmp_path, ch1):
    """Two channels of module `chan`; a `config` takes ch1 from library ``ch1``. In `ours` it is an
    engine or a level, in `other` something that can't be mapped."""
    work = LIB + """
module top (input logic clk, input logic rst);
  rv_if #(.T(byte)) a (clk, rst), b (clk, rst), c (clk, rst), d (clk, rst);
  src s0 (.clk, .rst, .y(a)); src s1 (.clk, .rst, .y(c));
  sink k0 (.clk, .rst, .x(b)); sink k1 (.clk, .rst, .x(d));
  chan ch0 (.clk, .rst, .x(a), .y(b)); chan ch1 (.clk, .rst, .x(c), .y(d));
endmodule"""
    head = "module chan (input logic clk, input logic rst, rv_if.cons x, rv_if.prod y);"
    core = "endmodule\nmodule core (input logic clk, input logic rst, rv_if.cons x, rv_if.prod y);"
    ff = "  always_ff @(posedge clk) begin end"
    files = {
        "work": work, "ours": f"{head}\n{ff}\nendmodule",
        "level": f"{head}\n  core e (.*);\n{core}\n{ff}\nendmodule",
        "other": f"{head}\n  core e (.*);\n  logic n; always_ff @(posedge clk) n <= x.valid;\n{core}\n{ff}\nendmodule",
        "pick": f"config pick; design work.top; cell rv_if use work.rv_if; cell chan use ours.chan;"
                f" instance top.ch1 use {ch1}.chan; endconfig"}
    opts = pyslang.ast.CompilationOptions()
    opts.topModules = {"pick"}
    bag, sm = pyslang.Bag([opts]), pyslang.SourceManager()
    loader = pyslang.driver.SourceLoader(sm)
    for n, text in files.items():
        f = tmp_path / f"{n}.sv"
        f.write_text(text)
        if n in ("work", "pick"):
            loader.addFiles(str(f))
        else:
            loader.addLibraryFiles(n, str(f))
    c = pyslang.ast.Compilation(bag)
    for t in loader.loadAndParseSources(bag):
        c.addSyntaxTree(t)
    assert not [d for d in c.getAllDiagnostics() if d.isError()]
    cm = ChannelMapper(lambda t: DataTypeInt(bits=t.bitWidth, signed=False))
    # the libraries belong to the loader
    return cm.map(c.getRoot().topInstances[0]), cm, (c, sm, loader)


@pytest.mark.parametrize("lib, names", [("ours", {"ch0", "ch1"}), ("level", {"ch0", "ch1.e"})])
def test_each_instance_is_the_module_that_a_config_chose(tmp_path, lib, names):
    chans, cm, keep = _from_libraries(tmp_path, lib)
    assert len(chans) == 4
    assert {n for n in cm.instances if n.startswith("ch")} == names
    assert {m.definition.sourceLibrary.name for n, m in cm.instances.items() if n.startswith("ch")} == {"ours", lib}


def test_a_refused_part_is_named_with_its_library_and_nothing_else(tmp_path):
    chans, cm, keep = _from_libraries(tmp_path, "other")
    assert chans is None
    (e,) = cm.reporter.errors
    assert "top.ch1: module chan of library other is neither an engine nor a slot" in str(e)


MODEL = """
module quick (input logic clk, input logic rst, rv_if.cons x, rv_if.prod y, rv_if.prod req, rv_if.cons ans);
  int n;
  %s
  eng e (.clk, .rst, .x(x), .y(y));
endmodule
module over (input logic clk, input logic rst, rv_if.cons x, rv_if.prod y, rv_if.prod req, rv_if.cons ans);
  quick q (.*);
endmodule
"""


def _map_model(inside, simulation=True, req=".T(byte)"):
    """A model with two unused ports, below another level, in the place of a detailed part."""
    return _map(f"""{IO}
      rv_if #({req}) p (clk, rst); rv_if #(.T(byte), .BUF(2)) q (clk, rst);
      over m (.clk, .rst, .x(i), .y(o), .req(p), .ans(q)); eng s (.clk, .rst, .x(p), .y(q));""",
                simulation=simulation, lib=LIB + MODEL % inside)


def test_a_model_may_leave_ports_unused_and_have_initial_blocks():
    ch, rep, _ = _map_model('initial n = 3; initial if (n > 4) $fatal(1, "no");')
    assert not rep.errors
    assert _ends(ch) == {"i": (None, "m.q.e", 2), "o": ("m.q.e", None, 4),
                         "p": ("m.q", "s", 2), "q": ("s", "m.q", 4)}
    idle = {n: (c.producer.idle, c.consumer.idle) for n, c in ch.items() if c.producer.idle or c.consumer.idle}
    assert idle == {"p": (True, False), "q": (False, True)}
    assert (ch["p"].producer.port, ch["q"].consumer.port) == ("req", "ans")
    assert not ch["p"].producer.is_pins


@pytest.mark.parametrize("inside, more, msg", [
    ("", dict(simulation=False), "no producer"),
    ("initial n = 3;", dict(simulation=False), "does something itself"),
    ("initial begin #1 n = 3; end", {}, "does something itself"),
    ("initial if (n == 0) @(posedge clk) n = 3;", {}, "does something itself"),
    ("task t(); #1 n = 3; endtask initial t();", {}, "does something itself"),
    ("always_ff @(posedge clk) n <= 3;", {}, "does something itself"),
    ("", dict(req=".T(byte), .PUT_TASK(0)"), "PUT_TASK is 0"),
])
def test_what_a_model_may_not(inside, more, msg):
    ch, rep, _ = _map_model(inside, **more)
    assert ch is None
    assert any(msg in e.message for e in rep.errors), [e.message for e in rep.errors]


def test_an_end_that_nothing_is_connected_to_is_no_idle_end():
    ch, rep, _ = _map(TWO % ("m", "m") + "rv_if #(.T(byte)) m (clk, rst); rv_if #(.T(byte)) v (clk, rst);", simulation=True)
    assert ch is None and any("no producer" in e.message for e in rep.errors)
