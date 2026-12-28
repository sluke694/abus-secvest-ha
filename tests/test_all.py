import asyncio
from unittest.mock import patch
import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry
from custom_components.abus_secvest.api import SecvestApi, SecvestCertificateError, SecvestAuthError
from homeassistant.util import dt as dt_util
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
    # wartet auch auf das einmalige Lesen des Protokolls
    await hass.async_block_till_done(wait_background_tasks=True)
    assert e.state is ConfigEntryState.LOADED
    if options:
        f = await hass.config_entries.options.async_init(e.entry_id)
        f = await hass.config_entries.options.async_configure(f["flow_id"], options)
        assert f["type"] is FlowResultType.CREATE_ENTRY, f
        await hass.async_block_till_done(wait_background_tasks=True)
    panel.log.clear()
    return e

async def call(hass, svc, ent, **kw):
    await hass.services.async_call("alarm_control_panel", svc, {"entity_id": ent, **kw}, blocking=True)
    await hass.async_block_till_done()

async def refresh(hass, e):
    e.runtime_data._steps.clear(); await e.runtime_data.async_refresh(); await hass.async_block_till_done()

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
    c._last_used = 0; assert c.slow_connects == 0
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

async def test_few_requests_and_transition(hass, panel):
    e = await setup(hass, panel); c = e.runtime_data
    seen = []
    hass.bus.async_listen("state_changed", lambda ev: ev.data["entity_id"] == ALL and seen.append(ev.data["new_state"].state))
    await call(hass, "alarm_arm_away", ALL)
    assert [m for m, _, _ in panel.log] == ["GET"] + ["PUT"] * 4
    assert seen == ["arming", "armed_away"]
    assert hass.states.get(ALL).attributes["letzte_schaltdauer_s"] is not None
    panel.log.clear(); await c.async_refresh()
    assert [p for _, p, _ in panel.log] == ["/system/partitions/", "/alarms/"]
    panel.states["2"] = "unset"; panel.log.clear(); await c.async_refresh(); await hass.async_block_till_done()
    assert [p for _, p, _ in panel.log if "logs" not in p] == ["/system/partitions/", "/alarms/"] and hass.states.get(EG).state == "disarmed"
    assert panel.connects == 2  # Einrichtung und Betrieb

async def test_command_overtakes_poll(hass, panel):
    e = await setup(hass, panel); c = e.runtime_data
    panel.delay = 0.1; c._steps.clear()
    poll = hass.async_create_task(c.async_refresh())
    await asyncio.sleep(0.25)
    await hass.services.async_call("alarm_control_panel", "alarm_arm_away", {"entity_id": EG}, blocking=True)
    assert not poll.done()
    assert hass.states.get(EG).state == "armed_away"
    await poll; await hass.async_block_till_done()
    assert hass.states.get(EG).state == "armed_away"
    assert len(hass.states.async_all("binary_sensor")) == 7

async def test_backoff(hass, panel):
    e = await setup(hass, panel); c = e.runtime_data
    assert c.update_interval.total_seconds() == 10
    panel.installer = True
    for want in (20, 40, 80, 120, 120):
        await c.async_refresh(); assert c.update_interval.total_seconds() == want
    panel.installer = False; await c.async_refresh()
    assert c.update_interval.total_seconds() == 10

async def test_keepalive(hass, panel):
    e = await setup(hass, panel); c = e.runtime_data
    async def poll(slow):
        # reuse setzt den Zähler zurück, deshalb Verbindung und Zähler vorgeben
        with patch.object(type(c), "_async_read", return_value=c.data):
            c.api.slow_connects = slow; await c.async_refresh()
        return c.update_interval.total_seconds()
    assert [await poll(n) for n in (0, 1, 2, 0, 3, 0)] == [10, 10, 5, 5, 5, 5]
    assert [await poll(n) for n in (5, 6, 1)] == [30, 30, 30]
    c._slow_since -= 901
    assert [await poll(n) for n in (6, 0, 1, 2)] == [10, 10, 10, 5]
    c.api.slow_connects = 1; await c.async_refresh()
    assert c.api.slow_connects == 1
    c.api._last_used -= 5; await c.async_refresh()
    assert c.api.slow_connects == 0
    assert hass.states.get(ALL).attributes["verbindungsaufbau_s"] == 0

async def test_server_closed_idle_connection(hass, panel):
    e = await setup(hass, panel); c = e.runtime_data
    import socket
    c.api._conn.sock.shutdown(socket.SHUT_RD)
    await call(hass, "alarm_arm_away", EG)
    assert len(panel.puts()) == 1 and hass.states.get(EG).state == "armed_away"

async def test_internal_as_night(hass, panel):
    panel.no_inner = {"4"}
    e = await setup(hass, panel, {"internal_mode": "night", "status_interval": 10, "scan_interval": 30, "code_arm_required": False})
    assert hass.states.get(ALL).attributes["supported_features"] == 2 | 4
    await call(hass, "alarm_arm_night", ALL)
    assert panel.states == {"1": "partset", "2": "partset", "3": "partset", "4": "unset"}
    assert hass.states.get(ALL).state == hass.states.get(EG).state == "armed_night"
    with pytest.raises(HomeAssistantError): await call(hass, "alarm_arm_home", ALL)
    await call(hass, "alarm_disarm", ALL)
    assert hass.states.get(ALL).state == "disarmed"

async def test_slow_handshake_every_poll(hass, panel):
    e = await setup(hass, panel); c = e.runtime_data; seen = []
    with patch("custom_components.abus_secvest.api.SLOW_CONNECT", -1):
        for i in range(7):
            if i % 3 == 2: c._steps.clear()
            c.api._disconnect(); await c.async_refresh(); seen.append(c.update_interval.total_seconds())
    assert seen == [10, 5, 5, 5, 30, 30, 30]

EIN = "alarm_control_panel.secvest_bereich_1"

@pytest.mark.parametrize("zone_ids", [False, True])
async def test_zones_missing_after_reload(hass, panel, zone_ids):
    """Der Fehler vom 28.12.: Teilbereich ohne gemeldete Melder wurde still ausgelassen."""
    panel.zone_ids = zone_ids
    e = await setup(hass, panel); panel.no_inner = {"4"}
    panel.no_zones = {"1": 99}
    assert await hass.config_entries.async_reload(e.entry_id); await hass.async_block_till_done()
    assert hass.states.get(EIN).state == "disarmed"
    await call(hass, "alarm_arm_home", ALL)
    assert panel.states == {"1": "partset", "2": "partset", "3": "partset", "4": "unset"}
    assert hass.states.get(ALL).state == "armed_home"
    panel.states["1"] = "unset"; await refresh(hass, e)
    assert hass.states.get(ALL).state == "disarmed"
    panel.no_inner = {"1", "4"}
    with pytest.raises(HomeAssistantError, match="Bereich 1"): await call(hass, "alarm_arm_home", ALL)
    assert hass.states.get(ALL).state == "disarmed"

async def test_zones_missing_on_first_setup(hass, panel):
    panel.zone_ids = False; panel.no_zones = {"1": 1}
    await setup(hass, panel)
    assert hass.states.get(EIN).state == "disarmed"

async def test_partition_added_later(hass, panel):
    panel.zone_ids = False; panel.no_zones = {"1": 2}
    e = await setup(hass, panel)
    assert hass.states.get(EIN) is None
    await refresh(hass, e)
    assert hass.states.get(EIN).state == "disarmed"

async def test_refusal_contradicts_zones(hass, panel):
    """Anlage lehnt leer ab, obwohl ein Melder intern überwacht wird: Fehler statt Auslassen."""
    await setup(hass, panel)
    panel.no_inner = {"1"}
    with pytest.raises(HomeAssistantError, match="Bereich 1"): await call(hass, "alarm_arm_home", ALL)
    assert hass.states.get(ALL).state == "disarmed"

async def test_close_aborts_poll_but_not_command(hass, panel):
    import time
    e = await setup(hass, panel); c = e.runtime_data
    panel.delay = 3; poll = hass.async_create_task(c.async_refresh()); await asyncio.sleep(0.3)
    t = time.monotonic(); await c.api.close(); assert time.monotonic() - t < 1
    await poll; n = panel.connects
    await c.async_refresh(); assert panel.connects == n
    await asyncio.sleep(3)  # Server-Thread der abgebrochenen Anfrage
    panel.delay = 0; await hass.config_entries.async_reload(e.entry_id); await hass.async_block_till_done()
    panel.delay = 0.2; c = e.runtime_data
    cmd = hass.async_create_task(c.async_switch(["1", "2", "3", "4"], "set")); await asyncio.sleep(0.3)
    await c.api.close(); await cmd
    assert set(panel.states.values()) == {"set"}

TRG = "sensor.secvest_alarm_trigger"

def log(ts, zone=None, desc=None, kind="alarm", n=0):
    ev = {"timestamp": str(ts)} | ({"zone": zone} if zone else {})
    return {"id": str((ts << 8) + n), "type": kind, "desc": desc or f"Einbruch Z{zone} Alarm", "events": [ev]}

async def done(hass):
    await hass.async_block_till_done(wait_background_tasks=True)

async def test_trigger_from_log(hass, panel):
    from custom_components.abus_secvest.coordinator import _panel_time
    now = _panel_time(dt_util.now())
    panel.logs = [log(now - 90000, "204"), log(now - 100, kind="normal", desc="Ben 001 TB 1 aktiv"), {"kaputt": 1}, 7]
    e = await setup(hass, panel); c = e.runtime_data; await done(hass)
    s = hass.states.get(TRG)
    assert s.state == "Fenster 204" and s.attributes["alarm_aktiv"] is False and s.attributes["quelle"] == "Protokoll der Anlage"
    # neuer Alarm: sofort Vermutung, dann Protokoll; neueste Einträge zuerst
    panel.log_delay = 0.5
    panel.zones["2"]["203"] = "open"; await refresh(hass, e); panel.log.clear(); panel.states["2"] = "set-alarm"
    panel.logs = [log(now + 1, "203", n=1), log(now, "202"), *panel.logs]
    poll = hass.async_create_task(c.async_refresh()); await asyncio.sleep(0.3)
    assert hass.states.get(TRG).state == "Vermutlich Fenster 203"
    assert hass.states.get(EG).state == "triggered"
    await poll; await done(hass)
    s = hass.states.get(TRG)
    assert s.state == "Fenster 202" and s.attributes["weitere_melder"] == ["Fenster 203"] and s.attributes["alarm_aktiv"] is True
    assert s.attributes["meldung"] == "Einbruch Z202 Alarm"
    assert sum("logs" in p for _, p, _ in panel.log) == 1 and "$filter=timestamp%20ge%20" in [p for _, p, _ in panel.log if "logs" in p][0]
    # bleibt nach Quittieren, Unscharf und Neuladen
    panel.states["2"] = "acknowledged"; await c.async_refresh()
    panel.states["2"] = "unset"; panel.zones["2"]["203"] = "closed"; await c.async_refresh(); await done(hass)
    assert hass.states.get(TRG).state == "Fenster 202" and hass.states.get(TRG).attributes["alarm_aktiv"] is False
    panel.log.clear()
    assert await hass.config_entries.async_reload(e.entry_id); await done(hass)
    assert hass.states.get(TRG).state == "Fenster 202"
    assert [p for _, p, _ in panel.log if "logs" in p][0].split("%20")[-1].isdigit()  # nie alles lesen

async def test_trigger_second_alarm_and_retry(hass, panel):
    from custom_components.abus_secvest.coordinator import _panel_time
    e = await setup(hass, panel); c = e.runtime_data; await done(hass)
    assert hass.states.get(TRG).state == "unknown"
    now = _panel_time(dt_util.now())
    with patch("custom_components.abus_secvest.coordinator.LOG_RETRY", 0.2):
        c._alarm_active = True; await c.async_refresh()  # voriger Alarm endet jetzt
        panel.logs = [log(now - 5000, "202")]; c._start_lookup(1); await asyncio.sleep(0.2); c._reported_at = None
        panel.states["1"] = "partset-alarm"; await c.async_refresh(); await asyncio.sleep(0.05)
        assert hass.states.get(TRG).state == "Melder nicht ermittelt"
        panel.logs = [log(_panel_time(dt_util.now()) + 2, None, "Gehäuse Sabo"), *panel.logs]
        await done(hass)
    assert hass.states.get(TRG).state == "Gehäuse Sabo"

async def test_trigger_from_alarm_list_and_without_log(hass, panel):
    from custom_components.abus_secvest.coordinator import _panel_time
    ev = events(hass); e = await setup(hass, panel); c = e.runtime_data; await done(hass); panel.log.clear()
    panel.alarms = [{"type": "4", "id": "9", "ui-string": "Einbruch", "affects-zone": "202"}]; panel.states["2"] = "set-alarm"
    await c.async_refresh(); await done(hass)
    assert hass.states.get(TRG).state == "Fenster 202" and len(ev) == 1
    panel.logs = [log(_panel_time(dt_util.now()), "202")]; c._start_lookup(1); await done(hass)
    assert len(ev) == 1 and hass.states.get(TRG).attributes["quelle"] == "Protokoll der Anlage"
    panel.alarms = []; panel.states["2"] = "unset"; panel.zones["1"]["201"] = "open"; await refresh(hass, e); await done(hass)
    c._reported_at -= 121; panel.states["1"] = "set-alarm"
    with patch("custom_components.abus_secvest.coordinator.LOG_RETRY", 0), patch.object(type(c.api), "get_log_alarms", side_effect=__import__("custom_components.abus_secvest.api", fromlist=["x"]).SecvestConnectionError("x")):
        await c.async_refresh(); await done(hass)
    assert hass.states.get(TRG).state == "Vermutlich Fenster 201"

async def test_restart_during_alarm(hass, panel):
    from custom_components.abus_secvest.coordinator import _panel_time
    panel.states["2"] = "set-alarm"; panel.zones["1"]["201"] = "open"
    panel.logs = [log(_panel_time(dt_util.now()) - 7200, "203"), log(_panel_time(dt_util.now()) - 50000, "202")]
    await setup(hass, panel); await done(hass)
    assert hass.states.get(TRG).state == "Fenster 203"

def events(hass):
    from pytest_homeassistant_custom_component.common import async_capture_events
    return async_capture_events(hass, "abus_secvest_alarm")

def now(): 
    from custom_components.abus_secvest.coordinator import _panel_time
    return _panel_time(dt_util.now())

@pytest.mark.parametrize("via_ha", [True, False])
async def test_short_alarm_between_polls(hass, panel, via_ha):
    """28.12.: Alarm ausgelöst und beendet, bevor HA wieder hinsah."""
    panel.logs = [log(now() - 2000, "202")]
    e = await setup(hass, panel); c = e.runtime_data; ev = events(hass)
    await call(hass, "alarm_arm_away", ALL); await done(hass)
    panel.logs = [log(now(), None, "Alarmabbruch B001", n=2), log(now(), "203", n=1), *panel.logs]
    if via_ha:
        panel.states["2"] = "set-alarm"; await call(hass, "alarm_disarm", ALL)
    else:
        panel.states = dict.fromkeys("1234", "unset"); await c.async_refresh()
    await done(hass)
    assert [x.data["melder"] for x in ev] == ["Fenster 203"]
    assert ev[0].data["weitere_melder"] == [] and ev[0].data["quelle"] == "Protokoll der Anlage"
    assert hass.states.get(TRG).state == "Fenster 203"
    # derselbe Melder noch einmal, danach nichts Neues
    await call(hass, "alarm_arm_away", ALL); await done(hass)
    panel.logs = [log(now() + 5, "203", n=9), *panel.logs]
    await call(hass, "alarm_disarm", ALL); await done(hass)
    assert len(ev) == 2
    await call(hass, "alarm_arm_away", ALL); await call(hass, "alarm_disarm", ALL); await done(hass)
    assert len(ev) == 2

async def test_alarm_only_in_log_while_armed(hass, panel):
    e = await setup(hass, panel); c = e.runtime_data; ev = events(hass)
    await call(hass, "alarm_arm_away", ALL)
    panel.logs = [log(now(), "204")]
    await c.async_refresh(); await done(hass); assert not ev
    c._log_read -= 61; await c.async_refresh(); await done(hass)
    assert [x.data["melder"] for x in ev] == ["Fenster 204"]
    # Die Anlage zeigt ihn kurz darauf auch im Zustand: keine zweite Meldung
    panel.states["3"] = "set-alarm"; await c.async_refresh(); await done(hass)
    assert len(ev) == 1 and hass.states.get(ALL).state == "triggered" and hass.states.get(TRG).state == "Fenster 204"
    # Folgemelder ergänzt, ohne neu zu melden
    panel.logs = [log(now() + 1, "202"), *panel.logs]
    c._log_read -= 61; await c.async_refresh(); await done(hass)
    assert len(ev) == 1 and hass.states.get(TRG).attributes["weitere_melder"] == ["Fenster 202"]

@pytest.mark.parametrize("age,count", [(5000, 0), (60, 1)])
async def test_restart_reports_only_fresh(hass, panel, age, count):
    panel.logs = [log(now() - 90000, "202")]
    e = await setup(hass, panel); ev = events(hass)
    assert hass.states.get(TRG).state == "Fenster 202"
    assert await hass.config_entries.async_reload(e.entry_id); await done(hass); assert not ev
    panel.logs = [log(now() - age, "203"), *panel.logs]
    assert await hass.config_entries.async_reload(e.entry_id); await done(hass)
    assert hass.states.get(TRG).state == "Fenster 203" and len(ev) == count

async def test_alarm_without_readable_log(hass, panel):
    from custom_components.abus_secvest.api import SecvestConnectionError
    e = await setup(hass, panel); c = e.runtime_data; ev = events(hass)
    panel.zones["1"]["201"] = "open"; await refresh(hass, e); panel.states["1"] = "set-alarm"
    with patch("custom_components.abus_secvest.coordinator.LOG_RETRY", 0), patch.object(type(c.api), "get_log_alarms", side_effect=SecvestConnectionError("x")):
        await c.async_refresh(); await done(hass)
    assert [x.data["melder"] for x in ev] == ["Vermutlich Fenster 201"]

async def test_state_first_on_slow_panel(hass, panel):
    """Langsame Melderabfrage: Der Zustand kommt trotzdem sofort und vor jedem Schritt."""
    e = await setup(hass, panel); c = e.runtime_data
    panel.states["2"] = "set-alarm"; c._steps.clear(); panel.delay = 0.2
    with patch("custom_components.abus_secvest.coordinator.DETAIL_BUDGET", 0.3):
        poll = hass.async_create_task(c.async_refresh()); await asyncio.sleep(0.35)
        assert not poll.done() and hass.states.get(EG).state == "triggered"
        await poll; assert c.update_interval.total_seconds() == 5
        for _ in range(8): await c.async_refresh()
    await done(hass)
    paths = [p for _, p, _ in panel.log if "logs" not in p]
    assert all(b == "/system/partitions/" for a, b in zip(paths, paths[1:]) if a != "/system/partitions/")
    assert {f"/system/partitions-{i}/zones/" for i in "1234"} | {"/faults/", "/alarms/"} <= set(paths)

async def test_restored_entry_is_no_alarm(hass, panel):
    """28.12.: "Einbruch Z204 ok" nach dem Abbruch wurde als Auslöser gezeigt."""
    n = now(); panel.logs = [log(n - 5000, "202", desc="Einbruch Z202 ok", n=3), log(n - 5001, None, "Alarmabbruch B001", n=2), log(n - 5002, "203", n=1)]
    e = await setup(hass, panel); ev = events(hass)
    s = hass.states.get(TRG); assert s.state == "Fenster 203" and s.attributes["weitere_melder"] == []
    await call(hass, "alarm_arm_away", ALL)
    panel.logs = [log(n, "202", desc="Einbruch Z202 ok"), *panel.logs]
    await call(hass, "alarm_disarm", ALL); await done(hass)
    assert not ev and hass.states.get(TRG).state == "Fenster 203"

async def test_panel_clock_wrong(hass, panel):
    """Uhr geht 40 min vor und wird dann zurückgestellt."""
    from email.utils import format_datetime
    import datetime as dt
    from http.server import BaseHTTPRequestHandler as H
    shift = [2400]
    with patch.object(H, "date_time_string", lambda self, ts=None: format_datetime(dt.datetime.now(dt.UTC) + dt.timedelta(seconds=shift[0]), usegmt=True)):
        panel.logs = [log(now() - 90000, "202")]
        e = await setup(hass, panel); c = e.runtime_data; ev = events(hass)
        await call(hass, "alarm_arm_away", EG); assert hass.states.get(ALL).attributes["uhr_abweichung_min"] == 40
        # echter Zeitpunkt vor 40 min, sieht laut HA-Uhr frisch aus: nach Neustart nicht melden
        panel.logs = [log(now(), "203"), *panel.logs]
        assert await hass.config_entries.async_reload(e.entry_id); await done(hass)
        assert hass.states.get(TRG).state == "Fenster 203" and not ev
        c = e.runtime_data; shift[0] = 0
        panel.logs = [*panel.logs, log(now() - 1500, "204")]
        c._start_lookup(1); await done(hass)
        assert [x.data["melder"] for x in ev] == ["Fenster 204"]
        c._start_lookup(1); await done(hass); assert len(ev) == 1
