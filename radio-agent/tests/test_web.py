import json
from pathlib import Path
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from unittest.mock import patch

from radio_agent.web import create_server, resolve_audio_path


class WebDashboardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.env_file = self.root / '.env'
        self.log_dir = self.root / 'data'
        self.log_dir.mkdir()
        self.env_file.write_text(
            'VOLC_API_KEY=secret-volc-key-123\n'
            'DEEPSEEK_API_KEY=sk-secret-deepseek-456\n'
            'RADIO_TX_GAIN=0.7\n'
            'RADIO_TX_LEAD_IN_SECONDS=0.4\n',
            encoding='utf-8',
        )
        run_dir = self.log_dir / '20261217-140000-abcdef12'
        run_dir.mkdir()
        (run_dir / 'events.jsonl').write_text(
            json.dumps({'timestamp': '2026-12-17T06:00:00+00:00', 'event': 'run_started', 'mode': 'run'}) + '\n'
            + json.dumps({'timestamp': '2026-12-17T06:00:01+00:00', 'event': 'backend_router_ready', 'active': 'cascade'}) + '\n'
            + json.dumps({'timestamp': '2026-12-17T06:00:02+00:00', 'event': 'listening'}) + '\n',
            encoding='utf-8',
        )
        t1 = run_dir / '0001-aaaa1111'
        t1.mkdir()
        (t1 / 'turn.json').write_text(json.dumps({
            'turn_id': '0001-aaaa1111',
            'status': 'completed',
            'user_text': '豆包豆包 今天天气怎么样',
            'assistant_text': '今天晴天，适合出门。',
            'transmission': 'completed',
            'started_at': '2026-12-17T06:00:05+00:00',
        }, ensure_ascii=False), encoding='utf-8')
        (t1 / 'rx.wav').write_bytes(b'RIFF' + b'\x00' * 100)

        t2 = run_dir / '0002-bbbb2222'
        t2.mkdir()
        (t2 / 'turn.json').write_text(json.dumps({
            'turn_id': '0002-bbbb2222',
            'status': 'ignored_empty_transcript',
            'user_text': '',
            'assistant_text': '',
            'transmission': 'skipped_empty_transcript',
            'started_at': '2026-12-17T06:00:10+00:00',
        }, ensure_ascii=False), encoding='utf-8')

        self.server = create_server(self.env_file, self.log_dir, host='127.0.0.1', port=0)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        self.tmp.cleanup()

    def _get(self, path, headers=None):
        req = urllib.request.Request(f'http://127.0.0.1:{self.port}{path}', headers=headers or {})
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, resp.read(), resp.headers

    def _post_json(self, path, payload):
        body = json.dumps(payload).encode('utf-8')
        req = urllib.request.Request(
            f'http://127.0.0.1:{self.port}{path}',
            data=body,
            headers={'Content-Type': 'application/json'},
            method='POST',
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode('utf-8'))

    def test_status_never_exposes_secrets(self):
        with patch('radio_agent.web.find_radio_pids', return_value=[12345]):
            status, raw, _ = self._get('/api/status')
        self.assertEqual(status, 200)
        text = raw.decode('utf-8')
        self.assertNotIn('secret-volc-key-123', text)
        self.assertNotIn('sk-secret-deepseek-456', text)
        data = json.loads(text)
        self.assertTrue(data['running'])
        self.assertEqual(data['active_backend'], 'cascade')
        self.assertEqual(data['tx_settings']['RADIO_TX_GAIN'], 0.7)

    def test_runs_and_turns_filtering(self):
        _, raw, _ = self._get('/api/runs')
        runs = json.loads(raw)['runs']
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]['turn_count'], 2)
        self.assertEqual(runs[0]['valid_turn_count'], 1)

        _, raw_all, _ = self._get('/api/runs/20261217-140000-abcdef12/turns?hide_empty=0')
        self.assertEqual(len(json.loads(raw_all)['turns']), 2)

        _, raw_valid, _ = self._get('/api/runs/20261217-140000-abcdef12/turns?hide_empty=1')
        turns = json.loads(raw_valid)['turns']
        self.assertEqual(len(turns), 1)
        self.assertEqual(turns[0]['turn_id'], '0001-aaaa1111')
        self.assertIn('rx.wav', turns[0]['audio_files'])

    def test_audio_streaming_and_path_traversal_blocked(self):
        status, data, headers = self._get(
            '/api/runs/20261217-140000-abcdef12/turns/0001-aaaa1111/audio/rx.wav',
            headers={'Range': 'bytes=0-15'},
        )
        self.assertEqual(status, 206)
        self.assertEqual(len(data), 16)
        self.assertTrue(data.startswith(b'RIFF'))
        self.assertEqual(headers.get('Accept-Ranges'), 'bytes')

        self.assertIsNone(resolve_audio_path(self.log_dir, '..', '0001-aaaa1111', 'rx.wav'))
        self.assertIsNone(resolve_audio_path(self.log_dir, '20261217-140000-abcdef12', '0001-aaaa1111', 'turn.json'))

        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._get('/api/runs/20261217-140000-abcdef12/turns/0001-aaaa1111/audio/turn.json')
        self.assertEqual(ctx.exception.code, 404)

    def test_tx_settings_update_preserves_secrets_and_rejects_unknown_keys(self):
        status, resp = self._post_json('/api/settings/tx', {'RADIO_TX_GAIN': 0.9, 'RADIO_TX_LEAD_IN_SECONDS': 0.5})
        self.assertEqual(status, 200)
        self.assertEqual(resp['tx_settings']['RADIO_TX_GAIN'], 0.9)
        self.assertEqual(resp['tx_settings']['RADIO_TX_LEAD_IN_SECONDS'], 0.5)

        env_text = self.env_file.read_text(encoding='utf-8')
        self.assertIn('VOLC_API_KEY=secret-volc-key-123', env_text)
        self.assertIn('DEEPSEEK_API_KEY=sk-secret-deepseek-456', env_text)
        self.assertIn('RADIO_TX_GAIN=0.9', env_text)

        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._post_json('/api/settings/tx', {'VOLC_API_KEY': 'hacked'})
        self.assertEqual(ctx.exception.code, 400)

    def test_persona_and_max_reply_update(self):
        status, resp = self._post_json('/api/settings/persona', {
            'VOLC_SPEAKER': 'zh_female_vv_jupiter_bigtts',
            'RADIO_MAX_REPLY_SECONDS': 35,
            'RADIO_SYSTEM_ROLE': '你是温柔故事姐姐。\n用简单中文讲故事。',
        })
        self.assertEqual(status, 200)
        self.assertEqual(resp['persona']['VOLC_SPEAKER'], 'zh_female_vv_jupiter_bigtts')
        self.assertEqual(resp['persona']['RADIO_MAX_REPLY_SECONDS'], 35.0)
        self.assertEqual(resp['persona']['RADIO_SYSTEM_ROLE'], '你是温柔故事姐姐。 用简单中文讲故事。')
        env_text = self.env_file.read_text(encoding='utf-8')
        self.assertIn('VOLC_API_KEY=secret-volc-key-123', env_text)
        self.assertIn('RADIO_MAX_REPLY_SECONDS=35.0', env_text)

        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._post_json('/api/settings/persona', {'RADIO_MAX_REPLY_SECONDS': 999})
        self.assertEqual(ctx.exception.code, 400)


if __name__ == '__main__':
    unittest.main()
