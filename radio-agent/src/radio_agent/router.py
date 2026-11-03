"""Voice-command backend router: switch models mid-conversation by speech.

RouterClient implements the same five-method contract as cloud.RealtimeClient
and cloud_cascade.CascadeClient (open/begin/send_audio/finish_input/close) and
holds one instance of each backend. The engine never changes: it talks to the
router, the router delegates every call to the active backend.

Switch commands are matched against the ASR transcript after each turn:
  - active=e2e, "切换到DeepSeek"   -> O2.0 answers naturally; the router flips
    to cascade for the NEXT turn.
  - active=cascade, "换回豆包"     -> the interceptor hook (set here, honored by
    CascadeClient) skips DeepSeek and synthesizes a fixed confirmation through
    the cascade TTS, then the router flips to e2e.

Both backends stay alive, so each model keeps its own conversation context
(e2e dialog_id / cascade history) across switches within a session.
"""
import os
from pathlib import Path

from dotenv import dotenv_values

SWITCH_CONFIRM = '好的，已切换回豆包。'
DEFAULT_TO_CASCADE = '切换到deepseek,切换到深度求索,换deepseek'
DEFAULT_TO_E2E = '切换到豆包,切换回豆包,换回豆包'

_OPEN = object()


def normalize(text):
    """Drop punctuation/spaces and lowercase so transcripts match spoken forms."""
    return ''.join(ch for ch in str(text).lower() if ch.isalnum())


def _phrases(value, default):
    raw = value or default
    return [normalize(p) for p in raw.split(',') if p.strip()]


class RouterClient:
    def __init__(self, settings, journal, env_file=None, active='e2e', clients=None):
        self.settings, self.journal = settings, journal
        if clients is None:
            from .cloud import RealtimeClient
            from .cloud_cascade import CascadeClient
            clients = {'e2e': RealtimeClient(settings, journal),
                       'cascade': CascadeClient(settings, journal, env_file)}
        self.clients = clients
        self.active = active if active in clients else 'e2e'
        self.ws = None
        env = dict(os.environ)
        if env_file and Path(env_file).exists():
            env = {**dotenv_values(env_file), **env}
        self.to_cascade = _phrases(env.get('RADIO_SWITCH_TO_CASCADE'), DEFAULT_TO_CASCADE)
        self.to_e2e = _phrases(env.get('RADIO_SWITCH_TO_E2E'), DEFAULT_TO_E2E)
        cascade = self.clients.get('cascade')
        if cascade is not None:
            cascade.interceptor = self._intercept_switch
        self.journal.emit('backend_router_ready', active=self.active)

    def match(self, text):
        normalized = normalize(text)
        if any(p in normalized for p in self.to_cascade):
            return 'cascade'
        if any(p in normalized for p in self.to_e2e):
            return 'e2e'
        return None

    def _cascade_ready(self):
        cascade = self.clients['cascade']
        return bool(getattr(cascade, 'cascade').deepseek_api_key)

    async def _intercept_switch(self, question, turn):
        """Cascade hook: answer "switch back to doubao" with fixed audio, no LLM call."""
        if self.match(question) == 'e2e':
            self.journal.emit('voice_command', command='switch_to_e2e', text=question)
            turn.event('voice_command_intercepted', backend='cascade')
            return SWITCH_CONFIRM
        return None

    async def open(self):
        client = self.clients[self.active]
        if getattr(client, 'ws', None) is None:
            await client.open()
        self.ws = _OPEN

    async def begin(self, turn):
        client = self.clients[self.active]
        if getattr(client, 'ws', None) is None:
            await client.open()
        await client.begin(turn)
        self.ws = _OPEN

    async def send_audio(self, packet):
        await self.clients[self.active].send_audio(packet)

    async def finish_input(self):
        result = await self.clients[self.active].finish_input()
        target = self.match(result.turn.data.get('user_text', ''))
        if target and target != self.active:
            if target == 'cascade' and not self._cascade_ready():
                self.journal.emit('switch_rejected', to=target, reason='missing DEEPSEEK_API_KEY')
            else:
                previous, self.active = self.active, target
                self.journal.emit('backend_switched', frm=previous, to=target)
        return result

    async def close(self, reset=False):
        for client in self.clients.values():
            await client.close(reset=reset)
        self.ws = None
