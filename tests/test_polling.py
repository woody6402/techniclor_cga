"""Isolated integration tests using a minimal Home Assistant API stand-in.

Run: python3 -m unittest discover -s tests -v
No router or Home Assistant installation is required.
"""
import asyncio
import importlib.util
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1] / 'custom_components' / 'technicolor_cga'


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, ROOT / file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Entity:
    def async_write_ha_state(self):
        self.writes = getattr(self, 'writes', 0) + 1


def load_sensors():
    modules = {}
    for name in ('homeassistant', 'homeassistant.const', 'homeassistant.components',
                 'homeassistant.components.sensor', 'homeassistant.helpers',
                 'homeassistant.helpers.event', 'homeassistant.helpers.entity', 'cga_test'):
        modules[name] = ModuleType(name)
    const = modules['homeassistant.const']
    for key in ('HOST', 'SCAN_INTERVAL'):
        setattr(const, 'CONF_' + key, key.lower())
    const.UnitOfInformation = SimpleNamespace(BYTES='B')
    sensor = modules['homeassistant.components.sensor']
    sensor.SensorEntity = Entity
    sensor.SensorStateClass = SimpleNamespace(MEASUREMENT='measurement', TOTAL_INCREASING='total_increasing')
    sensor.SensorDeviceClass = SimpleNamespace(DATA_SIZE='data_size')
    modules['homeassistant.helpers.entity'].EntityCategory = SimpleNamespace(DIAGNOSTIC='diagnostic')
    modules['homeassistant.helpers.event'].async_track_time_interval = Mock()
    modules['cga_test.const'] = ModuleType('cga_test.const')
    modules['cga_test.const'].DOMAIN = 'technicolor_cga'
    modules['cga_test.polling'] = load('polling', 'polling.py')
    with patch.dict(sys.modules, modules):
        return load('cga_test.sensor', 'sensor.py')


sensor = load_sensors()
RouterPoller = sensor.RouterPoller


def make_api():
    row = {'LockStatus': 'Locked', 'PowerLevel': '2 dBmV', 'SNRLevel': '41 dB'}
    return SimpleNamespace(
        system=Mock(return_value={'CMStatus': 'OPERATIONAL'}),
        dhcp=Mock(return_value={'IPAddressGW': '192.168.0.1', 'PoolEnable': True}),
        aDev=Mock(return_value={'hostTbl': [{'physaddress': 'aa', 'ipaddress': '192.168.0.2', 'active': 'true'}]}),
        levels=Mock(return_value={'DSTbl': [row, dict(row, LockStatus='Unlocked', PowerLevel='99 dBmV', SNRLevel='0 dB')], 'USTbl': [row], 'ErrTbl': [{'Correcteds': '3', 'Uncorrectables': '0'}]}),
        wifi=Mock(return_value={str(i): {'RadioEnable': 'true', 'Channel': str(channel)} for i, channel in ((1, 11), (2, 100))}),
        interfaces=Mock(return_value={'WANEthernet': {'Status': 'Up'}, 'WANStats': {k: '10' for k in ('PacketsReceived','PacketsSent','BytesReceived','BytesSent','ErrorsReceived','ErrorsSent')}, 'LANEtherTable': [{'Status': 'Up'}]}),
        throughput=Mock(return_value={'state': 0, 'ThrptDnload': '1363394412544', 'ThrptUpload': '397971668992', 'ThrptDnstream': '1782579', 'ThrptUpstream': '142336'}),
    )


def executor(fn):
    return asyncio.get_running_loop().run_in_executor(None, fn)


class PollingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.api = make_api()
        self.hass = SimpleNamespace(async_add_executor_job=executor,
                                    data={'technicolor_cga': {'test': {'api': self.api}}})
        self.poller = RouterPoller(self.hass, self.api)

    async def test_round_counts_failure_recovery(self):
        await self.poller.async_refresh()
        for fn in vars(self.api).values():
            self.assertEqual(fn.call_count, 1)
        self.api.levels.assert_called_once_with()
        self.api.interfaces.assert_called_once_with()
        self.api.dhcp.side_effect = TimeoutError('offline')
        await self.poller.async_refresh()
        self.assertEqual(set(self.poller.data), {'system'})
        self.assertEqual(self.api.aDev.call_count, 1)
        self.api.dhcp.side_effect = None
        await self.poller.async_refresh()
        self.assertEqual(len(self.poller.data), 7)

    async def test_outage_logged_once_until_full_recovery(self):
        with self.assertLogs('polling', level='DEBUG') as logs:
            self.api.dhcp.side_effect = TimeoutError('offline')
            await self.poller.async_refresh()
            await self.poller.async_refresh()
            self.api.dhcp.side_effect = None
            self.api.wifi.return_value = {'1': {'RadioEnable': 'true'}, '2': None}
            await self.poller.async_refresh()
            self.api.wifi.return_value = {'1': {'RadioEnable': 'true'}, '2': {'RadioEnable': 'true'}}
            self.api.throughput.return_value = None
            await self.poller.async_refresh()
            await self.poller.async_refresh()
            self.api.dhcp.side_effect = TimeoutError('offline again')
            await self.poller.async_refresh()
        self.assertEqual([r.levelname for r in logs.records],
                         ['WARNING', 'DEBUG', 'DEBUG', 'INFO', 'WARNING'])
        self.assertIn('recovered', logs.records[3].getMessage())

    async def test_partial_wifi_starts_outage(self):
        self.api.wifi.return_value = {'1': {'RadioEnable': 'true'}, '2': None}
        with self.assertLogs('polling', level='WARNING') as logs:
            await self.poller.async_refresh()
        self.assertIn('wifi', logs.output[0])

    async def test_stop_and_overlap(self):
        pending = asyncio.get_running_loop().create_future()
        self.hass.async_add_executor_job = Mock(return_value=pending)
        task = asyncio.create_task(self.poller.async_refresh())
        await asyncio.sleep(0)
        self.assertFalse(await self.poller.async_refresh())
        stop = asyncio.create_task(self.poller.async_stop())
        await asyncio.sleep(0)
        self.assertFalse(stop.done())
        pending.set_result({'CMStatus': 'OPERATIONAL'})
        self.assertFalse(await task)
        await stop
        self.assertEqual(self.hass.async_add_executor_job.call_count, 1)
        self.assertFalse(await self.poller.async_refresh())
        self.assertEqual(self.poller.data, {})

    async def test_cancel_drains_inflight_request(self):
        pending = asyncio.get_running_loop().create_future()
        self.hass.async_add_executor_job = Mock(return_value=pending)
        task = asyncio.create_task(self.poller.async_refresh())
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        self.assertFalse(pending.cancelled())
        self.assertFalse(task.done())
        pending.set_result({'CMStatus': 'OPERATIONAL'})
        with self.assertRaises(asyncio.CancelledError):
            await task
        await self.poller.async_stop()
        self.assertEqual(self.hass.async_add_executor_job.call_count, 1)

    async def test_setup_entities_and_late_dhcp(self):
        self.api.dhcp.side_effect = TimeoutError('offline')
        entry = SimpleNamespace(entry_id='test', options={}, data={})
        entities = []
        timer = Mock(return_value=Mock())
        with patch.object(sensor, 'async_track_time_interval', timer):
            await sensor.async_setup_entry(self.hass, entry, lambda items, **kw: entities.extend(items))
            self.assertEqual(len(entities), 19)
            self.assertTrue(entities[0]._attr_available)
            self.assertFalse(entities[1]._attr_available)
            self.api.dhcp.side_effect = None
            tick = timer.call_args.args[1]
            await tick(None)
            self.assertEqual(len(entities), 21)
            self.assertTrue(all(e._attr_available for e in entities))
            self.assertEqual(self.api.dhcp.call_count, 2)
            self.assertEqual(self.api.aDev.call_count, 1)
            self.assertEqual(self.api.interfaces.call_count, 1)
            by_suffix = {e._attr_unique_id.removeprefix('test_'): e for e in entities}
            self.assertEqual(by_suffix['downstream_power'].state, 2)
            self.assertEqual(by_suffix['downstream_snr'].state, 41)
            self.assertEqual(by_suffix['downstream_correcteds']._attr_state_class, 'total_increasing')
            self.assertEqual(by_suffix['wan_bytes_received'].state, 1363394412544)
            self.assertEqual(by_suffix['wan_bytes_sent'].state, 397971668992)
            self.assertEqual(by_suffix['wan_bytes_received'].extra_state_attributes, {'source': 'overview/devStat', 'current_rate_bps': 1782579})
            self.assertEqual(by_suffix['wan_bytes_sent'].extra_state_attributes, {'source': 'overview/devStat', 'current_rate_bps': 142336})
            self.api.aDev.return_value = {'hostTbl': []}
            await tick(None)
            self.assertEqual(by_suffix['hosts'].state, 0)
            self.assertEqual(by_suffix['missing_inactive_hosts'].state, 1)
            counts = [fn.call_count for fn in vars(self.api).values()]
            for e in entities:
                await e.async_update()
            self.assertEqual(counts, [fn.call_count for fn in vars(self.api).values()])
            self.api.system.side_effect = TimeoutError('offline')
            await tick(None)
            self.assertTrue(all(not e._attr_available for e in entities))
            self.api.system.side_effect = None
            await tick(None)
            self.assertTrue(all(e._attr_available for e in entities))
            self.assertEqual(len(entities), 21)

    async def test_healthy_setup_fetches_each_group_once(self):
        entry = SimpleNamespace(entry_id='test', options={}, data={})
        entities = []
        with patch.object(sensor, 'async_track_time_interval', Mock(return_value=Mock())):
            await sensor.async_setup_entry(self.hass, entry, lambda items, **kw: entities.extend(items))
        self.assertEqual(len(entities), 21)
        for fn in vars(self.api).values():
            self.assertEqual(fn.call_count, 1)
        self.assertTrue(all(e._attr_available for e in entities))

    async def test_resume_after_failed_unload(self):
        await self.poller.async_stop()
        self.assertFalse(await self.poller.async_refresh())
        self.poller.resume()
        self.assertTrue(await self.poller.async_refresh())
        self.assertEqual(len(self.poller.data), 7)

    async def test_system_diagnostics_survive_failure_and_clear_on_recovery(self):
        system = sensor.TechnicolorCGASystemSensor(self.api, self.hass, 'test', 'router', 'System', {})
        system._poller = self.poller
        await self.poller.async_refresh()
        await system.async_update()
        first_success = system.extra_state_attributes['last_success']
        self.assertEqual(system.extra_state_attributes['poll_status'], 'ok')
        self.assertIsNotNone(first_success)
        self.api.system.side_effect = TimeoutError('secret token must not appear')
        await self.poller.async_refresh()
        await system.async_update()
        attrs = system.extra_state_attributes
        self.assertFalse(system._attr_available)
        self.assertEqual(attrs['poll_status'], 'timeout')
        self.assertEqual(attrs['failed_group'], 'system')
        self.assertEqual(attrs['last_success'], first_success)
        self.assertNotIn('secret', attrs['poll_error'])
        self.api.system.side_effect = None
        await self.poller.async_refresh()
        await system.async_update()
        self.assertTrue(system._attr_available)
        self.assertEqual(system.extra_state_attributes['poll_status'], 'ok')
        self.assertIsNone(system.extra_state_attributes['poll_error'])
        self.assertIsNone(system.extra_state_attributes['failed_group'])

    async def test_wifi_partial_failure_disabled_radio_and_recovery(self):
        radios = []
        for radio_id in ('1', '2'):
            entity = sensor.TechnicolorCGAWifiSensor(
                self.api, self.hass, 'test', 'router', 'WiFi', radio_id)
            entity._poller = self.poller
            radios.append(entity)
        await self.poller.async_refresh()
        last_success = self.poller.diagnostics['last_success']
        self.api.wifi.return_value = {'1': {'RadioEnable': 'false', 'Channel': '11'}, '2': None}
        await self.poller.async_refresh()
        for entity in radios:
            await entity.async_update()
        self.assertEqual(radios[0].state, 'Disabled')
        self.assertTrue(radios[0]._attr_available)
        self.assertFalse(radios[1]._attr_available)
        self.assertEqual(self.poller.diagnostics['failed_group'], 'wifi')
        self.assertEqual(self.poller.diagnostics['last_success'], last_success)
        self.assertIn('interfaces', self.poller.data)
        self.api.wifi.return_value['2'] = {'RadioEnable': 'true', 'Channel': '100'}
        await self.poller.async_refresh()
        await radios[1].async_update()
        self.assertTrue(radios[1]._attr_available)
        self.assertEqual(radios[1].state, 'Enabled')
        self.assertEqual(radios[1].extra_state_attributes['Channel'], '100')
        self.assertEqual(self.poller.diagnostics['poll_status'], 'ok')

    async def test_wan_bytes_latches_to_devstat_and_validates_state(self):
        entity = sensor.TechnicolorCGAWanBytesSensor(
            self.api, self.hass, 'test', 'router', 'WAN Bytes Received',
            'BytesReceived', 'ThrptDnload', 'ThrptDnstream',
        )
        entity._poller = self.poller
        self.api.throughput.return_value = {'state': 1, 'ThrptDnload': '12345'}
        await self.poller.async_refresh()
        await entity.async_update()
        self.assertFalse(entity._attr_available)
        self.api.throughput.return_value = {'state': 0, 'ThrptDnload': ''}
        await self.poller.async_refresh()
        await entity.async_update()
        self.assertFalse(entity._attr_available)
        self.api.throughput.return_value = {'state': '0', 'ThrptDnload': '999999999999', 'ThrptDnstream': '500000'}
        await self.poller.async_refresh()
        await entity.async_update()
        self.assertTrue(entity._attr_available)
        self.assertEqual(entity.state, 999999999999)
        self.assertEqual(entity.extra_state_attributes, {'source': 'overview/devStat', 'current_rate_bps': 500000})
        # Once latched onto devStat, a later None must NOT fall back to 32-bit dig_interface.
        self.api.throughput.return_value = None
        await self.poller.async_refresh()
        await entity.async_update()
        self.assertFalse(entity._attr_available)

    async def test_unsupported_throughput_endpoint_falls_back_to_dig_interface(self):
        self.api.throughput.return_value = None
        entry = SimpleNamespace(entry_id='test', options={}, data={})
        entities = []
        with patch.object(sensor, 'async_track_time_interval', Mock(return_value=Mock())):
            await sensor.async_setup_entry(self.hass, entry, lambda items, **kw: entities.extend(items))
        self.assertEqual(len(entities), 21)
        self.assertTrue(all(e._attr_available for e in entities))
        by_suffix = {e._attr_unique_id.removeprefix('test_'): e for e in entities}
        self.assertEqual(by_suffix['wan_bytes_received'].state, 10)
        self.assertEqual(by_suffix['wan_bytes_sent'].state, 10)
        self.assertEqual(by_suffix['wan_bytes_received'].extra_state_attributes, {'source': 'dig_interface'})
        self.assertEqual(by_suffix['wan_bytes_sent'].extra_state_attributes, {'source': 'dig_interface'})
        poller = self.hass.data['technicolor_cga']['test']['poller']
        self.assertEqual(poller.diagnostics['poll_status'], 'ok')
        self.assertIsNotNone(poller.diagnostics['last_success'])
        self.assertIsNone(poller.diagnostics['failed_group'])

    async def test_invalid_response(self):
        for invalid in (None, {}, [], 'invalid'):
            self.api.system.return_value = invalid
            await self.poller.async_refresh()
            self.assertEqual(self.poller.data, {})
        self.api.dhcp.assert_not_called()


if __name__ == '__main__':
    unittest.main()
