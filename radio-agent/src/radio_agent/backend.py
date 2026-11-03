"""Cloud backend selector: e2e (upstream default), cascade (Plan A+), or the
voice-command router that can switch between them mid-conversation.

RADIO_CLOUD_BACKEND=cascade routes engine.py through cloud_cascade.CascadeClient
(Volcengine bigmodel ASR -> DeepSeek -> Doubao TTS 2.0) without touching the
original cloud.RealtimeClient path. Any other value keeps the e2e behavior.

RADIO_VOICE_SWITCH=1 (default) wraps whichever backend is active in
router.RouterClient, so saying "切换到DeepSeek" / "换回豆包" into the radio
switches models from the next turn. Set RADIO_VOICE_SWITCH=0 for a plain client.
"""
import os
from pathlib import Path

from dotenv import dotenv_values

TRUTHY = ('', '1', 'true', 'yes', 'on')


def _load_env(env_file=None):
    env = dict(os.environ)
    if env_file and Path(env_file).exists():
        env = {**dotenv_values(env_file), **env}
    return env


def resolve_backend(env_file=None):
    return (_load_env(env_file).get('RADIO_CLOUD_BACKEND') or 'e2e').strip().lower()


def voice_switch_enabled(env_file=None):
    return (_load_env(env_file).get('RADIO_VOICE_SWITCH') or '1').strip().lower() in TRUTHY


def make_client(settings, journal, env_file=None):
    backend = resolve_backend(env_file)
    if voice_switch_enabled(env_file):
        from .router import RouterClient
        return RouterClient(settings, journal, env_file, active=backend)
    if backend == 'cascade':
        from .cloud_cascade import CascadeClient
        return CascadeClient(settings, journal, env_file)
    from .cloud import RealtimeClient
    return RealtimeClient(settings, journal)
