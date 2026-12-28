import ssl
import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry
from custom_components.abus_secvest.api import SecvestApi, SecvestCertificateError, SecvestAuthError
from .conftest import Panel, make_cert

D = "abus_secvest"
ALL = "alarm_control_panel.secvest_all_partitions"
EG = "alarm_control_panel.secvest_bereich_2"

async def setup(hass, panel, options=None):
    r = await hass.config_entries.flow.async_init(D, context={"source": "user"})
    assert r["type"] is FlowResultType.FORM
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {"host": " 127.0.0.1", "port": panel.port, "username": "grobi", "password": "geheim"})
    assert r["type"] is FlowResultType.CREATE_ENTRY, r
    e = r["result"]
    await hass.async_block_till_done()
    assert e.state is ConfigEntryState.LOADED
    if options:
        f = await hass.config_entries.options.async_init(e.entry_id)
        f = await hass.config_entries.options.async_configure(f["flow_id"], options)
        assert f["type"] is FlowResultType.CREATE_ENTRY, f
        await hass.async_block_till_done()
    panel.log.clear()
    return e

async def call(hass, svc, ent, **kw):
    await hass.services.async_call("alarm_control_panel", svc, {"entity_id": ent, **kw}, blocking=True)
    await hass.async_block_till_done()

async def refresh(hass, e):
    await e.runtime_data.async_refresh(); await hass.async_block_till_done()

async def test_entities_and_switching(hass, panel):
    e = await setup(hass, panel)
    assert hass.states.get(ALL).state == "disarmed"
    assert len([s for s in hass.states.async_all("alarm_control_panel")]) == 5
    assert hass.states.get("binary_sensor.secvest_fenster_203").state == "off"
    await call(hass, "alarm_arm_away", ALL)
    assert set(panel.states.values()) == {"set"}
    assert hass.states.get(ALL).state == "armed_away"
    await call(hass, "alarm_arm_home", EG)
    assert panel.puts()[-2:] == [("/system/partitions-2/", "unset"), ("/system/partitions-2/", "partset")]
    assert hass.states.get(EG).state == "armed_home"
    assert hass.states.get(ALL).state == "armed_home"
    await call(hass, "alarm_disarm", ALL)
    assert set(panel.states.values()) == {"unset"}
    assert await hass.config_entries.async_unload(e.entry_id)

async def test_open_zone(hass, panel):
    e = await setup(hass, panel)
    panel.zones["2"]["203"] = "open"
    panel.faults = [{"type": "5000", "id": "1", "ui-string": "Z203"}]
    await refresh(hass, e)
    assert hass.states.get("binary_sensor.secvest_fenster_203").state == "on"
    assert hass.states.get("binary_sensor.secvest_fault").state == "off"
    with pytest.raises(HomeAssistantError, match="Bereich 2: Blockiert durch: Z203"): await call(hass, "alarm_arm_away", ALL)
    assert panel.states == {"1": "set", "2": "unset", "3": "set", "4": "set"}
    assert hass.states.get(ALL).state == "disarmed"
    panel.silent = True
    with pytest.raises(HomeAssistantError, match="Offen: Fenster 203"): await call(hass, "alarm_arm_away", EG)

async def test_alarm_and_fault(hass, panel):
    e = await setup(hass, panel)
    panel.states["2"] = "set-alarm"; panel.alarms = [{"type": "4", "id": "9", "ui-string": "Einbruch Z202"}]
    panel.faults = [{"type": "1170", "id": "2", "ui-string": "REP01 Batt schwach"}]
    await refresh(hass, e)
    assert hass.states.get(EG).state == hass.states.get(ALL).state == "triggered"
    assert hass.states.get("binary_sensor.secvest_alarm").attributes["meldungen"] == ["Einbruch Z202"]
    assert hass.states.get("binary_sensor.secvest_fault").attributes["meldungen"] == ["REP01 Batt schwach"]
    with pytest.raises(HomeAssistantError, match="zuerst unscharf"): await call(hass, "alarm_arm_away", EG)
    await call(hass, "alarm_disarm", EG)
    assert [s for _, s in panel.puts()] == ["acknowledged", "unset"]
    assert panel.states["2"] == "unset"

async def test_code(hass, panel):
    await setup(hass, panel, {"scan_interval": 30, "code": "1234", "code_arm_required": False})
    s = hass.states.get(ALL)
    assert s.attributes["code_format"] == "number" and s.attributes["code_arm_required"] is False
    await call(hass, "alarm_arm_home", ALL)
    for bad in ({}, {"code": "9"}):
        with pytest.raises(ServiceValidationError): await call(hass, "alarm_disarm", ALL, **bad)
    assert panel.states["1"] == "partset"
    await call(hass, "alarm_disarm", ALL, code="1234")
    assert panel.states["1"] == "unset"

async def test_auth_stops(hass, panel):
    e = await setup(hass, panel)
    panel.password = "neu"
    await refresh(hass, e); await refresh(hass, e)
    assert len(panel.log) == 1
    flows = hass.config_entries.flow.async_progress()
    assert flows[0]["step_id"] == "reauth_confirm"
    r = await hass.config_entries.flow.async_configure(flows[0]["flow_id"], {"username": "grobi", "password": "neu"})
    assert r["reason"] == "reauth_successful"
    await hass.async_block_till_done()
    assert hass.states.get(ALL).state == "disarmed"

async def test_installer_and_recovery(hass, panel):
    e = await setup(hass, panel)
    panel.installer = True; await refresh(hass, e)
    assert hass.states.get(ALL).state == "unavailable"
    panel.installer = False; await refresh(hass, e)
    assert hass.states.get(ALL).state == "disarmed"

async def test_old_firmware_and_empty_partition(hass, panel):
    panel.missing = {"/faults/", "/alarms/"}; panel.zones["4"] = {}
    await setup(hass, panel)
    assert hass.states.get("alarm_control_panel.secvest_bereich_4") is None
    await call(hass, "alarm_arm_away", ALL)
    assert hass.states.get(ALL).state == "armed_away"

async def test_put_answer_lost(hass, panel):
    await setup(hass, panel); panel.drop_put = True
    await call(hass, "alarm_arm_away", EG)
    assert panel.puts() == [("/system/partitions-2/", "set")] and hass.states.get(EG).state == "armed_away"

async def test_reconfigure_and_bad_login(hass, panel):
    e = await setup(hass, panel)
    r = await hass.config_entries.flow.async_init(D, context={"source": "reconfigure", "entry_id": e.entry_id})
    d = {"host": "127.0.0.1", "port": panel.port, "username": "grobi"}
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {**d, "password": "x"})
    assert r["errors"] == {"base": "invalid_auth"}
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {**d, "password": "geheim"})
    assert r["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()

async def test_tls(panel, pem, tmp_path, socket_enabled):
    a = SecvestApi("127.0.0.1", panel.port, "grobi", "geheim")
    await a.get_partitions()
    a._disconnect(); await a.get_partitions()
    b = SecvestApi("127.0.0.1", panel.port, "grobi", "geheim", "00"); n = len(panel.log)
    with pytest.raises(SecvestCertificateError): await b.get_partitions()
    assert len(panel.log) == n
    await a.close()
    old = Panel(pem, ciphers="AES128-SHA:@SECLEVEL=0")
    c = SecvestApi("127.0.0.1", old.port, "grobi", "geheim")
    assert len(await c.get_partitions()) == 4
    c._last_used = 0
    s = c._session; await c.get_partitions(); assert c._conn.sock.session_reused
    await c.close(); old.stop()

@pytest.mark.parametrize("hide", [False, True])
async def test_partition_without_inner_zones(hass, panel, hide):
    panel.no_inner = {"4"}; panel.hide_inner = hide
    e = await setup(hass, panel)
    og = "alarm_control_panel.secvest_bereich_4"
    for before in ("alarm_disarm", "alarm_arm_away"):
        await call(hass, before, ALL)
        await call(hass, "alarm_arm_home", ALL)
        assert panel.states == {"1": "partset", "2": "partset", "3": "partset", "4": "unset"}
        assert hass.states.get(ALL).state == "armed_home"
        assert hass.states.get(og).state == "disarmed"
        assert hass.states.get(ALL).attributes["intern_nicht_ueberwacht"] == ["Bereich 4"]
    with pytest.raises(HomeAssistantError, match="keinen Melder, der intern"): await call(hass, "alarm_arm_home", og)
    await call(hass, "alarm_disarm", EG)
    assert hass.states.get(ALL).state == "disarmed"
    await call(hass, "alarm_arm_away", ALL)
    assert set(panel.states.values()) == {"set"} and hass.states.get(ALL).state == "armed_away"
    panel.states["4"] = "unset"; await refresh(hass, e)
    assert hass.states.get(ALL).state == "disarmed"
    panel.zones["2"]["202"] = "open"; await call(hass, "alarm_disarm", ALL)
    with pytest.raises(HomeAssistantError, match="Bereich 2: Blockiert"): await call(hass, "alarm_arm_home", ALL)
    assert hass.states.get(ALL).state == "disarmed"
