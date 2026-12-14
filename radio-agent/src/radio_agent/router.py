"""Voice-command backend router: switch models mid-conversation by speech.

RouterClient implements the same five-method contract as cloud.RealtimeClient
and cloud_cascade.CascadeClient (open/begin/send_audio/finish_input/close) and
holds one instance of each backend. The engine never changes: it talks to the
router, the router delegates every call to the active backend.

A switch command must be the WHOLE utterance (after dropping an optional wake
word such as "豆包，" and polite filler), so ordinary chat that merely mentions
DeepSeek or 豆包 never flips the backend:
  "豆包，切换deepseek" / "切换到深度求索吧"  -> switch
  "deepseek和豆包哪个好" / "不要切换deepseek" -> normal chat

  - active=e2e, switch to DeepSeek -> O2.0's own reply is replaced by a fixed
    confirmation synthesized through the cascade TTS, so the radio says
    "好的，已切换到DeepSeek。" in the same turn, and the next turn goes to DeepSeek.
    If that TTS call fails, O2.0's reply is aired instead; the switch still holds.
  - active=cascade, switch to 豆包 -> the interceptor hook (honored by
    CascadeClient) skips DeepSeek and speaks the confirmation, then flips to e2e.

Wake word (wake.py): the engine installs a gate on the router, which hands it
to both backends. Ignored turns pass straight through; for woken turns the
switch command is matched on the text AFTER the wake word
("豆包豆包，切换deepseek" -> "切换deepseek").

Both backends stay alive, so each model keeps its own conversation context
(e2e dialog_id / cascade history) across switches within a session.
"""
import os
from pathlib import Path

from dotenv import dotenv_values

SWITCH_CONFIRM = '好的，已切换回豆包。'
CASCADE_CONFIRM = '好的，已切换到DeepSeek。'
ALREADY = {'e2e': '现在用的就是豆包。', 'cascade': '现在用的就是DeepSeek。'}
MISSING_KEY = '还没有配置DeepSeek密钥，继续用豆包。'

# Extra whole-utterance phrases from .env stay supported (exact match only).
DEFAULT_TO_CASCADE = '切换到deepseek,切换到深度求索,换deepseek'
DEFAULT_TO_E2E = '切换到豆包,切换回豆包,换回豆包'

TARGET_NAMES = {
    'cascade': ('deepseek', 'deepsick', 'deepseak', 'deepseck', 'deepsea', 'dipseek',
                '深度求索', '迪普西克', '迪普希克', '迪普斯克', '帝普西克'),
    'e2e': ('豆包', '豆宝', '逗包', '斗包', 'doubao', '小台'),
}
WAKE_WORDS = ('豆包', '豆宝', '小台', 'deepseek', '深度求索', '喂', '嘿', 'hey')
SWITCH_VERBS = ('切换回', '切换到', '切换成', '切换为', '切换', '换回到', '换回', '换成', '换到',
                '换为', '换', '切回到', '切回', '切到', '切成', '改用', '改成', '改回',
                '使用', '用回', '用')
LEAD_FILLER = ('请你', '请', '麻烦你', '麻烦', '帮我', '给我', '那就', '那', '好', '我要', '我想', '现在')
TAIL_FILLER = ('模型', '模式', '一下', '吧', '啊', '呀', '哈', '了', '呢', '好吗', '可以吗', '谢谢')

_OPEN = object()


def normalize(text):
    """Drop punctuation/spaces and lowercase so transcripts match spoken forms."""
    return ''.join(ch for ch in str(text).lower() if ch.isalnum())


def _phrases(value, default):
    raw = value or default
    return {normalize(p) for p in raw.split(',') if p.strip()}


def _strip_prefixes(text, prefixes):
    changed = True
    while changed:
        changed = False
        for p in sorted(prefixes, key=len, reverse=True):
            if text.startswith(p) and len(text) > len(p):
                text, changed = text[len(p):], True
                break
    return text


def _strip_suffixes(text, suffixes):
    changed = True
    while changed:
        changed = False
        for s in sorted(suffixes, key=len, reverse=True):
            if text.endswith(s) and len(text) > len(s):
                text, changed = text[:-len(s)], True
                break
    return text


def core(text):
    """The utterance with wake word and filler removed, e.g. '豆包，请切换到DeepSeek吧' -> '切换到deepseek'."""
    value = normalize(text)
    stripped = _strip_suffixes(value, TAIL_FILLER)
    stripped = _strip_prefixes(stripped, LEAD_FILLER)
    for wake in sorted(WAKE_WORDS, key=len, reverse=True):
        # A wake word only counts when something follows it ("豆包切换deepseek").
        if stripped.startswith(wake) and len(stripped) > len(wake):
            rest = _strip_prefixes(stripped[len(wake):], LEAD_FILLER)
            if any(rest.startswith(v) for v in SWITCH_VERBS):
                stripped = rest
            break
    return stripped


def command_target(text, extra=None):
    """'cascade', 'e2e', or None. Only a bare switch command matches."""
    extra = extra or {}
    whole, stripped = normalize(text), core(text)
    for target, phrases in extra.items():
        if whole in phrases or stripped in phrases:
            return target
    for verb in sorted(SWITCH_VERBS, key=len, reverse=True):
        if stripped.startswith(verb):
            rest = stripped[len(verb):]
            rest = _strip_prefixes(rest, ('到', '成', '为', '回'))
            for target, names in TARGET_NAMES.items():
                if rest in names:
                    return target
            return None
    return None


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
        self._gate = None
        env = dict(os.environ)
        if env_file and Path(env_file).exists():
            env = {**dotenv_values(env_file), **env}
        self.to_cascade = _phrases(env.get('RADIO_SWITCH_TO_CASCADE'), DEFAULT_TO_CASCADE)
        self.to_e2e = _phrases(env.get('RADIO_SWITCH_TO_E2E'), DEFAULT_TO_E2E)
        cascade = self.clients.get('cascade')
        if cascade is not None:
            cascade.interceptor = self._intercept_switch
        self.journal.emit('backend_router_ready', active=self.active)

    @property
    def gate(self):
        return self._gate

    @gate.setter
    def gate(self, value):
        self._gate = value
        for client in self.clients.values():
            client.gate = value

    @staticmethod
    def _command_text(turn):
        return turn.data.get('command_text') or turn.data.get('user_text', '')

    def match(self, text):
        return command_target(text, {'cascade': self.to_cascade, 'e2e': self.to_e2e})

    def _cascade_ready(self):
        cascade = self.clients['cascade']
        return bool(getattr(cascade, 'cascade').deepseek_api_key)

    async def _intercept_switch(self, question, turn):
        """Cascade hook: answer switch commands with fixed audio, no LLM call."""
        target = self.match(question)
        if target == 'e2e':
            self.journal.emit('voice_command', command='switch_to_e2e', text=question)
            turn.event('voice_command_intercepted', backend='cascade')
            return SWITCH_CONFIRM
        if target == 'cascade':
            self.journal.emit('voice_command', command='switch_to_cascade', text=question)
            turn.event('voice_command_intercepted', backend='cascade')
            return ALREADY['cascade']
        return None

    async def _speak_instead(self, result, text):
        """Replace an e2e reply with a fixed line via cascade TTS; keep the original on failure."""
        cascade = self.clients.get('cascade')
        speak = getattr(cascade, 'speak', None)
        if speak is None:
            return result
        try:
            spoken = await speak(text, result.turn)
        except Exception as exc:
            redact = getattr(cascade, '_redact', str)
            self.journal.emit('switch_confirm_failed', error=redact(exc))
            return result
        result.audio[:] = spoken.audio
        result.sentence_ends[:] = spoken.sentence_ends
        result.turn.data['assistant_text'] = text
        result.turn.data['assistant_text_status'] = 'final'
        result.turn.data['spoken_text'] = text
        result.turn.save()
        result.turn.event('voice_command_confirmed', text=text)
        return result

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
        backend = self.active
        result = await self.clients[backend].finish_input()
        if getattr(result, 'ignored', False):
            return result  # no wake word: no reply, no switch
        target = self.match(self._command_text(result.turn))
        if not target:
            return result
        if target == backend:
            if backend == 'e2e':
                self.journal.emit('voice_command', command='switch_to_e2e', text=self._command_text(result.turn))
                result = await self._speak_instead(result, ALREADY['e2e'])
            return result
        if target == 'cascade' and not self._cascade_ready():
            self.journal.emit('switch_rejected', to=target, reason='missing DEEPSEEK_API_KEY')
            return await self._speak_instead(result, MISSING_KEY)
        if backend == 'e2e':
            self.journal.emit('voice_command', command='switch_to_cascade', text=self._command_text(result.turn))
            result = await self._speak_instead(result, CASCADE_CONFIRM)
        self.active = target
        self.journal.emit('backend_switched', frm=backend, to=target)
        return result

    async def close(self, reset=False):
        for client in self.clients.values():
            await client.close(reset=reset)
        self.ws = None
