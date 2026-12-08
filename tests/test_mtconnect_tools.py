"""Tool life from MTConnect CuttingTool assets - sample shaped like an Okuma OSP agent (OkumaToolAssets 1.3)."""
from machine_monitor.drivers.mtconnect import parse_cutting_tools, tool_life_groups
from machine_monitor.store import Store
from machine_monitor.tool_life import group_left

OKUMA = """<?xml version="1.0"?>
<MTConnectAssets xmlns:m="urn:mtconnect.org:MTConnectAssets:1.3" xmlns="urn:okuma.com:OkumaToolAssets:1.3">
 <Header creationTime="2026-12-07T20:59:46Z" sender="HMC01" instanceId="1" version="1.3.0.17"/>
 <Assets>
  <CuttingTool serialNumber="1400" toolId="400001" timestamp="2026-12-07T20:58:07Z" deviceUuid="OKUMA.HMC01">
   <CuttingToolLifeCycle>
    <CutterStatus><Status>AVAILABLE</Status></CutterStatus>
    <ToolLife countDirection="DOWN" initial="3000" limit="0" type="MINUTES">2642</ToolLife>
    <ProgramToolGroup>0</ProgramToolGroup>
    <ProgramToolNumber>1400</ProgramToolNumber>
    <Location negativeOverlap="0" positiveOverlap="0" type="POT">31</Location>
   </CuttingToolLifeCycle>
  </CuttingTool>
  <CuttingTool serialNumber="20" toolId="400001" timestamp="2026-12-07T07:54:20Z" deviceUuid="OKUMA.HMC01">
   <CuttingToolLifeCycle>
    <CutterStatus><Status>AVAILABLE</Status></CutterStatus>
    <ToolLife countDirection="DOWN" initial="20000" limit="0" type="PART_COUNT">9324</ToolLife>
    <ProgramToolGroup>0</ProgramToolGroup>
    <ProgramToolNumber>20</ProgramToolNumber>
    <Location negativeOverlap="0" positiveOverlap="0" type="POT">5</Location>
   </CuttingToolLifeCycle>
  </CuttingTool>
  <CuttingTool serialNumber="5603" toolId="400001" timestamp="2026-12-07T07:51:52Z" deviceUuid="OKUMA.HMC01">
   <CuttingToolLifeCycle>
    <CutterStatus><Status>EXPIRED</Status></CutterStatus>
    <ToolLife countDirection="DOWN" initial="500" limit="0" type="MINUTES">-2</ToolLife>
    <ProgramToolNumber>5603</ProgramToolNumber>
   </CuttingToolLifeCycle>
  </CuttingTool>
  <CuttingTool serialNumber="77" toolId="400001" deviceUuid="OKUMA.HMC01">
   <CuttingToolLifeCycle>
    <CutterStatus><Status>AVAILABLE</Status></CutterStatus>
    <ToolLife countDirection="DOWN" initial="0" limit="0" type="MINUTES">0</ToolLife>
   </CuttingToolLifeCycle>
  </CuttingTool>
 </Assets>
</MTConnectAssets>"""


def test_parse_okuma_tools():
    t = {x["num"]: x for x in parse_cutting_tools(OKUMA)}
    assert set(t) == {1400, 20, 5603}                       # tool 77 has no life set -> left out
    assert t[1400] == {"num": 1400, "life_type": "minutes", "life": 3000.0, "used": 358.0, "expired": False, "pot": "31"}
    assert t[20]["life_type"] == "cycles" and t[20]["used"] == 10676.0 and not t[20]["expired"]
    assert t[5603]["expired"]


def test_count_up_tool():
    xml = """<MTConnectAssets><Assets><CuttingTool serialNumber="3"><CuttingToolLifeCycle>
      <ToolLife countDirection="UP" initial="0" limit="120" type="MINUTES">30</ToolLife>
      </CuttingToolLifeCycle></CuttingTool></Assets></MTConnectAssets>"""
    (t,) = parse_cutting_tools(xml)
    assert (t["life"], t["used"], t["expired"]) == (120.0, 30.0, False)


def test_groups_left():
    g = {x["grp"]: x for x in tool_life_groups(parse_cutting_tools(OKUMA))}
    assert group_left(g[-20]) == (9324, "parts")
    assert group_left(g[-1400]) == (2642, "min")
    assert group_left(g[-5603]) == (0, "min")              # expired: nothing left


def test_card_shows_parts_left(tmp_path):
    """The card: a minutes tool turned into parts with its running time per part, a parts tool directly."""
    st = Store(str(tmp_path / "t.db"))
    st.register_machine("m1", "HMC 01", "mtconnect")
    for g in tool_life_groups(parse_cutting_tools(OKUMA)):
        st.add_tool_life("m1", 1000.0, g)
    now = st.tool_life_now("m1")
    assert now[-1400]["left_amount"] == 2642 and now[-1400]["left_unit"] == "min"
    assert now[-20]["left_amount"] == 9324 and now[-20]["left_unit"] == "parts"
