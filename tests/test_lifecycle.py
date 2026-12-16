"""Exercise the real unload function with lightweight HA module stand-ins."""
import asyncio
import importlib.util
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

ROOT = Path(__file__).resolve().parents[1] / 'custom_components/technicolor_cga'


def load_lifecycle():
    modules = {name: ModuleType(name) for name in (
        'homeassistant', 'homeassistant.config_entries', 'homeassistant.core',
        'homeassistant.const', 'homeassistant.exceptions', 'lifecycle_test',
        'lifecycle_test.const', 'lifecycle_test.technicolor_cga')}
    modules['homeassistant.config_entries'].ConfigEntry = object
    modules['homeassistant.core'].HomeAssistant = object
    for key in ('HOST', 'USERNAME', 'PASSWORD'):
        setattr(modules['homeassistant.const'], 'CONF_' + key, key.lower())
    modules['homeassistant.exceptions'].ConfigEntryNotReady = RuntimeError
    modules['lifecycle_test.const'].DOMAIN = 'technicolor_cga'
    modules['lifecycle_test.const'].CONF_FORCE_LOGOUT = 'force_logout'
    modules['lifecycle_test.technicolor_cga'].TechnicolorCGA = Mock()
    spec = importlib.util.spec_from_file_location('lifecycle_test', ROOT / '__init__.py')
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, modules):
        spec.loader.exec_module(module)
    return module


integration = load_lifecycle()


class LifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_unload_waits_before_close(self):
        stopped = asyncio.Event()
        events = []

        async def stop():
            events.append('stop')
            await stopped.wait()

        async def unload(*args):
            events.append('unload')
            return True

        async def execute(fn):
            return fn()

        api = SimpleNamespace(close=Mock(side_effect=lambda: events.append('close')))
        entry_data = {'api': api, 'unsub': Mock(),
                      'poller': SimpleNamespace(async_stop=stop)}
        hass = SimpleNamespace(data={'technicolor_cga': {'test': entry_data}},
            async_add_executor_job=execute,
            config_entries=SimpleNamespace(async_forward_entry_unload=unload))
        task = asyncio.create_task(integration.async_unload_entry(hass, SimpleNamespace(entry_id='test')))
        await asyncio.sleep(0)
        api.close.assert_not_called()
        entry_data['api'].close.assert_not_called()
        stopped.set()
        self.assertTrue(await task)
        self.assertEqual(events, ['stop', 'unload', 'close'])
        self.assertNotIn('test', hass.data['technicolor_cga'])

    async def test_failed_unload_keeps_session_and_resumes(self):
        api = SimpleNamespace(close=Mock())
        poller = SimpleNamespace(async_stop=AsyncMock(), resume=Mock())
        start = Mock()
        entry_data = {'api': api, 'poller': poller, 'start_polling': start}
        hass = SimpleNamespace(data={'technicolor_cga': {'test': entry_data}},
            async_add_executor_job=AsyncMock(),
            config_entries=SimpleNamespace(async_forward_entry_unload=AsyncMock(return_value=False)))
        self.assertFalse(await integration.async_unload_entry(hass, SimpleNamespace(entry_id='test')))
        api.close.assert_not_called()
        hass.async_add_executor_job.assert_not_called()
        poller.resume.assert_called_once()
        start.assert_called_once()
        self.assertIs(hass.data['technicolor_cga']['test'], entry_data)
