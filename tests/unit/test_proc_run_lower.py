"""ProcMapper with ``lower_run`` (fw-hdl run-lowering-plan.md P0): a
``run()`` within the lowered subset is a task block marked ``lower``;
``tick(this[, n])`` is legal in it; what is outside the subset is
``FW-E-EMIT-RUN`` naming the construct. Without the option a ``run()``
that does more than hand off stays ``FW-E-EMIT-RUN``."""
import os

import pytest

from zuspec.fe.sv import class_from_typedef, compile, extern_stub_bodies
from zuspec.fe.sv.proc_mapper import ProcMapper
from zuspec.ir.core.data_type import DataTypeInt
from zuspec.ir.core.proc_block import ProcKind

SPEC = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", "..",
                                     "fw-hdl-spec"))
API = os.path.join(SPEC, "bindings", "sv")

pytestmark = pytest.mark.skipif(not os.path.isdir(API),
                                reason=f"fw-hdl-spec not found at {SPEC}")

SRC = '''`include "fw_hdl_macros.svh"
package p;
  import fw_hdl_pkg::*;
  class ok extends fw_component implements fw_run_if;
    `fw_component_utils(ok)
    fw_from_sync #(int) q;
    fw_to_sync   #(int) r;
    int n;
    virtual task run();
      int x;
      fw_reset_domain::wait_reset_done(this);
      forever begin
        q.get(x);
        for (int i = 0; i < 3; i++) begin
          x += i;
          fw_clock_domain::tick(this);
        end
        fw_clock_domain::tick(this, 2);
        n = x;
        r.put(x);
      end
    endtask
  endclass
  class bad extends fw_component implements fw_run_if;
    `fw_component_utils(bad)
    fw_from_sync #(int) q;
    virtual task run();
      int x;
      forever begin
        q.get(x);
        fw_time::delay(5ns);
        fw_reset_domain::wait_assert(this);
      end
    endtask
  endclass
endpackage
module __top; typedef p::ok OK; typedef p::bad BAD; endmodule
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


def _map(comp, name, **kw):
    m = ProcMapper(type_fn=_type, fields={"q": 0, "r": 1, "n": 2}, emit=True, **kw)
    blocks = m.map(class_from_typedef(comp, "__top", name))
    return m, blocks


def test_marked_for_lowering(comp):
    m, blocks = _map(comp, "OK", lower_run=True)
    assert m.reporter.errors == [], m.reporter.report()
    (b,) = blocks
    assert b.kind == ProcKind.TASK and b.lower and b.body


def test_without_the_option(comp):
    m, blocks = _map(comp, "OK")
    errs = [e.message for e in m.reporter.get_errors()]
    assert any(e.startswith("FW-E-EMIT-RUN: ok: implements fw_run_if") for e in errs), errs
    assert not blocks[0].lower


def test_outside_the_subset_is_named(comp):
    m, _ = _map(comp, "BAD", lower_run=True)
    errs = [e.message for e in m.reporter.get_errors()]
    assert any("FW-E-EMIT-RUN: bad: run(): 'fw_time::delay(5ns)'" in e for e in errs), errs
    assert any("'fw_reset_domain::wait_assert(this)'" in e for e in errs), errs


STD = os.path.join(SPEC, "std")

SRC_API = '''`include "fw_hdl_macros.svh"
package pa;
  import fw_hdl_pkg::*;
  import fw_hdl_std_pkg::*;
  interface class my_if;
    pure virtual task go(int x);
  endclass
  class api extends fw_component implements fw_run_if;
    `fw_component_utils(api)
    fw_port #(fw_get_if #(int)) req;
    fw_port #(fw_put_if #(int)) rsp;
    fw_port #(my_if) other;
    virtual task run();
      fw_get_if #(int) gi = req.get_if();
      fw_put_if #(int) pi = rsp.get_if();
      int x;
      forever begin
        gi.get(x);
`ifdef OTHER
        other.get_if().go(x);
`endif
        pi.put(x + 1);
      end
    endtask
  endclass
endpackage
module __top; typedef pa::api API; endmodule
'''


def _api_comp(defines):
    files = [os.path.join(API, "fw_hdl_pkg.sv"), os.path.join(STD, "fw_hdl_std_pkg.sv")]
    first = compile(files, incdirs=[API, STD], defines=dict(defines),
                    extra_text={"pa.sv": SRC_API})
    stubs = extern_stub_bodies(first.trees, ["fw_hdl_pkg"])["fw_hdl_pkg"]
    return compile(files, incdirs=[API, STD],
                   defines={"SV_WEAVE_INCLUDE_fw_hdl_pkg": '"fw_stub_bodies.svh"',
                            **dict(defines)},
                   include_text={"fw_stub_bodies.svh": stubs},
                   extra_text={"pa.sv": SRC_API}).check().compilation


def test_std_get_put_ports_are_in_the_subset():
    # P5: std's fw_get_if get and fw_put_if put through a port lower (to
    # pins); the calls are on the endpoint, the API locals dropped.
    m = ProcMapper(type_fn=_type, fields={}, emit=True, lower_run=True)
    (b,) = m.map(class_from_typedef(_api_comp({}), "__top", "API"))
    assert m.reporter.errors == [], m.reporter.report()
    assert b.lower and [(c.path, c.method) for c in b.port_calls] == [
        (["req"], "get"), (["rsp"], "put")]


def test_other_port_calls_are_left_to_synth():
    # P6: a call through any API port is in the front subset; whether it
    # lowers depends on the binding, which zuspec-synth checks.
    m = ProcMapper(type_fn=_type, fields={}, emit=True, lower_run=True)
    (b,) = m.map(class_from_typedef(_api_comp({"OTHER": "1"}), "__top", "API"))
    assert m.reporter.errors == [], m.reporter.report()
    assert b.lower and (["other"], "go") in [(c.path, c.method) for c in b.port_calls]
