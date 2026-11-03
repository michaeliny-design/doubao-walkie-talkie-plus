"""Backend selection smoke check: e2e default, cascade, and the voice router.

Usage: python verify_backend.py <directory containing the radio_agent package>
Run from the merged project, e.g.: python tools/verify_backend.py radio-agent/src
"""
import asyncio
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, sys.argv[1] if len(sys.argv) > 1 else '.')

from radio_agent.backend import make_client, resolve_backend, voice_switch_enabled
from radio_agent.settings import Settings
from radio_agent.journal import Journal
from radio_agent.cloud import RealtimeClient
from radio_agent.cloud_cascade import CascadeClient
from radio_agent.router import RouterClient

os.environ.pop('RADIO_CLOUD_BACKEND', None)
os.environ.pop('RADIO_VOICE_SWITCH', None)
os.environ.pop('DEEPSEEK_API_KEY', None)
assert resolve_backend() == 'e2e', 'default backend must stay e2e'
assert voice_switch_enabled(), 'voice switch defaults to on'

os.environ['RADIO_VOICE_SWITCH'] = '0'
assert not voice_switch_enabled()

with tempfile.TemporaryDirectory() as tmp:
    settings = Settings(app_id='app', access_key='secret', log_dir=Path(tmp))
    journal = Journal(settings, 'verify')

    journal.settings.api_key = 'e2e-key'

    # plain clients when the router is disabled
    os.environ.pop('RADIO_CLOUD_BACKEND', None)
    assert isinstance(make_client(settings, journal), RealtimeClient)
    os.environ['RADIO_CLOUD_BACKEND'] = 'cascade'
    cascade = make_client(settings, journal)
    assert isinstance(cascade, CascadeClient)
    assert cascade.ws is None  # lazy credential check: construction is safe
    try:
        asyncio.run(cascade.open())
        raise AssertionError('cascade open without DEEPSEEK_API_KEY must fail fast')
    except ValueError as exc:
        assert 'DEEPSEEK_API_KEY' in str(exc), exc

    # router: default active backend follows RADIO_CLOUD_BACKEND
    os.environ['RADIO_VOICE_SWITCH'] = '1'
    os.environ.pop('RADIO_CLOUD_BACKEND', None)
    router = make_client(settings, journal)
    assert isinstance(router, RouterClient)
    assert router.active == 'e2e'
    assert router.match('小台，切换到deepseek') == 'cascade'
    assert router.match('换回豆包') == 'e2e'
    assert router.match('今天几度') is None

    os.environ['RADIO_CLOUD_BACKEND'] = 'cascade'
    os.environ['DEEPSEEK_API_KEY'] = 'ds-verify'
    router = make_client(settings, journal)
    assert isinstance(router, RouterClient)
    assert router.active == 'cascade'
    assert router.clients['cascade'].interceptor is not None

    journal.close()

print('BACKEND VERIFY OK: plain e2e/cascade intact; router defaults on, follows '
      'RADIO_CLOUD_BACKEND, matches voice switch commands, fails fast without key')
