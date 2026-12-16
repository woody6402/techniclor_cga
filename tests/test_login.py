"""Login must never evict another router session."""
import importlib.util
from pathlib import Path
import unittest
from unittest.mock import Mock

path = Path(__file__).resolve().parents[1] / 'custom_components/technicolor_cga/technicolor_cga.py'
spec = importlib.util.spec_from_file_location('router_api', path)
api_module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(api_module)


def response(data):
    return Mock(status_code=200, json=Mock(return_value=data))


class LoginTests(unittest.TestCase):
    def setUp(self):
        self.api = api_module.TechnicolorCGA('user', 'password')
        self.api.session = Mock()
        self.api.session.cookies = {'auth': 'test-token'}

    def test_busy_session_is_not_evicted_then_recovers(self):
        self.api.logged = True
        self.api.session.post.return_value = response({'message': 'MSG_LOGIN_150'})
        with self.assertRaisesRegex(api_module.RouterSessionBusy, 'Existing session left untouched'):
            self.api.login()
        self.assertFalse(self.api.logged)
        self.assertEqual(self.api.session.post.call_count, 1)
        self.assertEqual(self.api.session.post.call_args.kwargs['data']['logout'], 'false')
        self.api.session.post.side_effect = [
            response({'salt': 'a', 'saltwebui': 'b'}), response({'error': 'ok'})]
        self.assertTrue(self.api.login())
        for call in self.api.session.post.call_args_list:
            self.assertEqual(call.kwargs['data']['logout'], 'false')
            self.assertEqual(call.kwargs['timeout'], (5, 15))

    def test_expired_ha_session_does_not_retry_data_if_browser_busy(self):
        self.api.session.get.return_value = response({'message': 'Unauthorized!'})
        self.api.session.post.return_value = response({'message': 'MSG_LOGIN_150'})
        with self.assertRaises(RuntimeError):
            self.api.call('data-endpoint')
        self.assertEqual(self.api.session.get.call_count, 2)  # Data, then session/menu.
        self.assertEqual(self.api.session.post.call_count, 1)

    def test_incomplete_challenge_does_not_submit_password(self):
        self.api.session.post.return_value = response({'salt': 'a'})
        with self.assertRaises(api_module.RouterLoginError) as caught:
            self.api.login()
        self.assertEqual(caught.exception.poll_status, 'login_failed')
        self.assertEqual(self.api.session.post.call_count, 1)

    def test_wifi_nested_envelopes_do_not_trigger_login(self):
        payload = {str(i): {
            "error": "ok", "message": "all values retrieved", "data": {
                "RadioEnable": "true", "OperatingStandards": standards,
                "Channel": channel, "OperatingChannelBandwidth": width,
                "AutoChannelEnable": "true", "SSIDEnable": "true",
                "SSID": "test-network", "BSSID": "00:00:00:00:00:00",
                "ModeEnabled": "WPA2-Personal", "EncryptionMethod": "AES",
                "SSIDAdvertisementEnabled": "true", "RegulatoryDomain": "EU",
            }} for i, standards, channel, width in (
                (1, "b,g,n", "11", "40MHz"), (2, "a,n,ac", "100", "80MHz"))}
        self.api.session.get.return_value = response(payload)
        self.api.login = Mock()
        radios = self.api.wifi()
        self.assertEqual(radios['1']['Channel'], '11')
        self.assertEqual(radios['2']['Channel'], '100')
        self.api.login.assert_not_called()
        self.assertEqual(self.api.session.get.call_count, 1)
        call = self.api.session.get.call_args
        self.assertIn('/api/v1/wifi/1,2/RadioEnable,', call.args[0])
        self.assertEqual(len(call.args[0].split('?_=', 1)[1]), 13)
        self.assertEqual(call.kwargs['timeout'], (5, 15))
        payload['2'] = {'error': 'error'}
        self.assertIsNone(self.api.wifi()['2'])
        self.api.login.assert_not_called()

    def test_wifi_unauthorized_retries_once(self):
        self.api.session.get.side_effect = [
            response({'message': 'Unauthorized!'}),
            response({'1': {'error': 'ok', 'data': {'RadioEnable': 'false'}}}),
        ]
        self.api.login = Mock()
        self.assertEqual(self.api.wifi()['1']['RadioEnable'], 'false')
        self.api.login.assert_called_once()
        self.assertEqual(self.api.session.get.call_count, 2)

    def test_wifi_invalid_response_is_not_mistaken_for_expired_login(self):
        self.api.login = Mock()
        for payload in (None, [], {}, {'error': 'unsupported'}):
            self.api.session.get.return_value = response(payload)
            with self.assertRaises(ValueError):
                self.api.wifi()
        self.api.login.assert_not_called()

    def test_opt_in_takes_over_busy_session_once(self):
        self.api.force_logout = True
        self.api.session.post.side_effect = [
            response({'message': 'MSG_LOGIN_150'}),
            response({'salt': 'a', 'saltwebui': 'b'}), response({'error': 'ok'}),
        ]
        self.assertTrue(self.api.login())
        self.assertEqual([c.kwargs['data']['logout'] for c in self.api.session.post.call_args_list],
                         ['false', 'true', 'false'])

    def test_opt_in_does_not_force_logout_for_unrelated_errors(self):
        self.api.force_logout = True
        self.api.session.post.return_value = response({'error': 'other error'})
        with self.assertRaises(api_module.RouterLoginError):
            self.api.login()
        self.assertEqual(self.api.session.post.call_count, 1)
        self.assertEqual(self.api.session.post.call_args.kwargs['data']['logout'], 'false')

    def test_opt_in_busy_retry_is_bounded(self):
        self.api.force_logout = True
        self.api.session.post.return_value = response({'message': 'MSG_LOGIN_150'})
        with self.assertRaises(api_module.RouterSessionBusy):
            self.api.login()
        self.assertEqual(self.api.session.post.call_count, 2)

    def test_throughput_unsupported_does_not_relogin(self):
        self.api.login = Mock()
        not_found = response({'error': 'error', 'message': 'Not Found'})
        not_found.status_code = 404
        invalid_json = Mock(status_code=200)
        invalid_json.json.side_effect = ValueError('not json')
        for resp in (
            not_found,
            invalid_json,
            response({'error': 'error', 'message': 'Invalid URL!'}),
            response({'error': 'ok', 'data': {}}),
        ):
            self.api.session.get.return_value = resp
            self.assertIsNone(self.api.throughput())
        self.api.login.assert_not_called()

    def test_throughput_unauthorized_retries_once(self):
        self.api.session.get.side_effect = [
            response({'error': 'error', 'message': 'Unauthorized access!'}),
            response({'error': 'ok', 'data': {'devStat': {'state': 0, 'ThrptDnload': '1234'}}}),
        ]
        self.api.login = Mock()
        self.assertEqual(self.api.throughput(), {'state': 0, 'ThrptDnload': '1234'})
        self.api.login.assert_called_once()
        self.assertEqual(self.api.session.get.call_count, 2)
    def test_throughput_invalid_structure_logs_without_values(self):
        self.api.session.get.return_value = response({
            'data': {'devStat': {}, 'token': 'secret-token'},
            'message': 'sensitive message',
        })
        self.api.session.get.return_value.status_code = 200
        with self.assertLogs('router_api', level='DEBUG') as logs:
            self.assertIsNone(self.api.throughput())
        message = ' '.join(logs.output)
        self.assertIn('HTTP 200', message)
        self.assertIn('devStat', message)
        self.assertNotIn('secret-token', message)
        self.assertNotIn('sensitive message', message)

    def test_throughput_non_json_logs_status_without_body(self):
        self.api.session.get.return_value.status_code = 500
        self.api.session.get.return_value.json.side_effect = ValueError('bad JSON')
        with self.assertLogs('router_api', level='DEBUG') as logs:
            self.assertIsNone(self.api.throughput())
        self.assertIn('HTTP 500', logs.output[0])
        self.assertIn('Response is not valid JSON', logs.output[0])

    def test_throughput_logs_missing_data_before_login_retry(self):
        self.api.session.get.side_effect = [
            response({'message': 'Unauthorized!'}),
            response({'data': {'devStat': {'state': 0}}}),
        ]
        self.api.login = Mock()
        with self.assertLogs('router_api', level='DEBUG') as logs:
            self.assertEqual(self.api.throughput(), {'state': 0})
        self.assertEqual(len(logs.output), 2)
        self.api.login.assert_called_once()

    def test_http_debug_one_line_per_call_and_no_credentials(self):
        self.api.session.post.return_value = response({'salt': 'secret-salt', 'saltwebui': 'secret-websalt'})
        with self.assertLogs('router_api', level='DEBUG') as logs:
            self.api._request_salt()
        self.assertEqual(len(logs.output), 1)
        self.assertIn('Login challenge OK (HTTP 200,', logs.output[0])
        self.assertIn('Login challenge received', logs.output[0])
        for secret in ('secret-salt', 'secret-websalt', 'seeksalthash', 'password'):
            self.assertNotIn(secret, logs.output[0])

    def test_timeout_logs_once_and_propagates(self):
        self.api.session.get.side_effect = api_module.requests.Timeout('secret URL')
        with self.assertLogs('router_api', level='DEBUG') as logs:
            with self.assertRaises(api_module.requests.Timeout):
                self.api.interfaces()
        self.assertEqual(len(logs.output), 1)
        self.assertIn('WAN/LAN interfaces NOK (HTTP no response,', logs.output[0])
        self.assertIn('Timeout', logs.output[0])
        self.assertNotIn('secret URL', logs.output[0])

    def test_request_logging_is_silent_without_debug(self):
        self.api.session.get.return_value = response({'data': {'counter': 1}})
        with self.assertNoLogs('router_api', level='INFO'):
            self.api.interfaces()

    def test_close_releases_session_without_router_logout(self):
        self.api.logged = True
        self.api.close()
        self.api.session.close.assert_called_once()
        self.api.session.get.assert_not_called()
        self.api.session.post.assert_not_called()
        self.assertFalse(self.api.logged)

    def test_levels_and_interfaces_always_fetch_fresh_data(self):
        for name in ('levels', 'interfaces'):
            self.api.session.get.reset_mock()
            self.api.session.get.side_effect = [
                response({'data': {'counter': 1}}),
                response({'data': {'counter': 2}}),
            ]
            fetch = getattr(self.api, name)
            self.assertEqual(fetch(), {'counter': 1})
            self.assertEqual(fetch(), {'counter': 2})
            self.assertEqual(self.api.session.get.call_count, 2)


if __name__ == '__main__':
    unittest.main()
