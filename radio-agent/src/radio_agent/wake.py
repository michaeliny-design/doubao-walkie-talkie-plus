"""Wake-word gate: only utterances that START with the wake word (default 豆包豆包) get a reply.

ASR output varies, so matching ignores punctuation, spaces and case, and folds
common homophones (豆宝/逗包/斗包/doubao ...) onto the configured characters:
  "豆包豆包，今天天气怎么样"  -> woken, rest "今天天气怎么样"
  "豆包 豆包 切换deepseek"    -> woken, rest "切换deepseek" (router still switches)
  "逗包逗包。你好" / "Doubao doubao 你好" -> woken
  "今天天气怎么样" / "豆包今天天气" -> ignored (no cloud reply, no PTT)
"""

import time

DEFAULT_WAKE_WORD = '豆包豆包'

# Characters an ASR engine commonly writes for the same syllable.
HOMOPHONES = {
    '豆': '豆逗斗都窦抖兜陡痘',
    '包': '包宝保饱报苞堡抱鲍褒薄',
}
# Pinyin a recognizer may emit instead of characters.
PINYIN = {'dou': '豆', 'bao': '包'}
# Short interjections tolerated before the wake word ("喂，豆包豆包 ...").
LEAD_INTERJECTIONS = ('喂', '嘿', '哎', '诶', '嗨', '那个', 'hey', 'hi')

_FOLD = {ch: canon for canon, group in HOMOPHONES.items() for ch in group}


def _units(text):
    """[(unit, end_index_in_original)] for alphanumerics only, homophones folded."""
    text = str(text)
    units, i = [], 0
    while i < len(text):
        ch = text[i]
        if not ch.isalnum():
            i += 1
            continue
        if ch.isascii() and ch.isalpha():
            j = i
            while j < len(text) and text[j].isascii() and text[j].isalpha():
                j += 1
            word, k = text[i:j].lower(), 0
            while k < len(word):
                for spelling, canon in PINYIN.items():
                    if word.startswith(spelling, k):
                        units.append((canon, i + k + len(spelling)))
                        k += len(spelling)
                        break
                else:
                    units.append((word[k], i + k + 1))
                    k += 1
            i = j
            continue
        units.append((_FOLD.get(ch, ch.lower()), i + 1))
        i += 1
    return units


def wake_key(word):
    return ''.join(u for u, _ in _units(word))


def match_wake(text, wake_word=DEFAULT_WAKE_WORD):
    """(True, rest) when text starts with the wake word, else (False, text). rest keeps original wording."""
    key = wake_key(wake_word)
    if not key:
        raise ValueError('Wake word must contain letters or characters')
    text = str(text or '')
    units = _units(text)
    seq = ''.join(u for u, _ in units)
    offsets = [0]
    for lead in sorted(LEAD_INTERJECTIONS, key=len, reverse=True):
        if seq.startswith(lead) and seq[len(lead):].startswith(key):
            offsets.insert(0, len(lead))
            break
    for start in offsets:
        if seq[start:start + len(key)] == key:
            end = units[start + len(key) - 1][1]
            rest = text[end:].lstrip(' \t\r\n,，.。!！?？、;；:：~～…-—')
            return True, rest
    return False, text


class WakeGate:
    """Callable hook shared by the clients and the engine: gate(text, turn) -> bool."""

    def __init__(self, settings):
        self.word = getattr(settings, 'wake_word', DEFAULT_WAKE_WORD) or DEFAULT_WAKE_WORD
        self.required = bool(getattr(settings, 'wake_required', True))
        self.follow_up_seconds = float(getattr(settings, 'follow_up_seconds', 30) or 0)
        self.follow_up_until = 0.0

    def open_follow_up(self):
        """Allow the next utterances without the wake word, for follow_up_seconds."""
        if self.follow_up_seconds <= 0:
            self.follow_up_until = 0.0
            return
        self.follow_up_until = time.monotonic() + self.follow_up_seconds

    def follow_up_open(self):
        return self.follow_up_seconds > 0 and time.monotonic() < self.follow_up_until

    def __call__(self, text, turn):
        text = text or ''
        matched, stripped = match_wake(text, self.word)
        follow_up = False
        if not self.required:
            woken, rest = True, text
            # Still drop a spoken wake word so commands after it keep working.
            if matched and stripped:
                rest = stripped
        elif matched:
            woken, rest = True, stripped
        elif self.follow_up_open():
            woken, rest = True, text
            follow_up = True
        else:
            woken, rest = False, text
        if not self.required:
            status = 'off'
        elif follow_up:
            status = 'follow_up'
        elif woken:
            status = 'detected'
        else:
            status = 'missing'
        turn.data['wake_word'] = status
        turn.data['command_text'] = rest if woken else ''
        turn.save()
        if follow_up:
            turn.event('wake_word_follow_up', remaining_seconds=round(self.follow_up_until - time.monotonic(), 1))
        elif woken:
            turn.event('wake_word_detected', required=self.required)
        else:
            # turn.event also lands in the run journal (events.jsonl) with the turn id.
            turn.event('wake_word_missing', text=text, wake_word=self.word)
        return woken
