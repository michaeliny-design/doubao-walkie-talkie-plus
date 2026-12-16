import asyncio
from collections import deque
import math
import wave

import numpy as np
import soxr
import sounddevice as sd
import webrtcvad
from aioc.device import audio_device, ConnectionGuard

RATE = 48000
FRAME_SAMPLES = 960  # 20 ms


def pcm16(samples):
    return np.clip(np.rint(samples), -32768, 32767).astype('<i2').tobytes()


def resample(data, source_rate, target_rate):
    samples = np.frombuffer(data, dtype='<i2').astype(np.float32)
    return pcm16(soxr.resample(samples, source_rate, target_rate))


def _biquad_coeffs(kind, cutoff_hz, rate, q=0.7071067811865476):
    """RBJ cookbook biquad; kind is 'lowpass' or 'highpass'."""
    cutoff_hz = min(max(float(cutoff_hz), 1.0), rate * 0.45)
    w0 = 2 * math.pi * cutoff_hz / rate
    cos_w0 = math.cos(w0)
    sin_w0 = math.sin(w0)
    alpha = sin_w0 / (2 * q)
    if kind == 'lowpass':
        b0, b1, b2 = (1 - cos_w0) / 2, 1 - cos_w0, (1 - cos_w0) / 2
    elif kind == 'highpass':
        b0, b1, b2 = (1 + cos_w0) / 2, -(1 + cos_w0), (1 + cos_w0) / 2
    else:
        raise ValueError(f'Unsupported biquad kind: {kind}')
    a0, a1, a2 = 1 + alpha, -2 * cos_w0, 1 - alpha
    return (b0 / a0, b1 / a0, b2 / a0, a1 / a0, a2 / a0)


def _biquad_filter(samples, coeffs):
    b0, b1, b2, a1, a2 = coeffs
    out = np.empty_like(samples)
    x1 = x2 = y1 = y2 = 0.0
    for i, x0 in enumerate(samples):
        y0 = b0 * x0 + b1 * x1 + b2 * x2 - a1 * y1 - a2 * y2
        out[i] = y0
        x2, x1 = x1, x0
        y2, y1 = y1, y0
    return out


def radio_bandpass(samples, rate, highpass_hz=300.0, lowpass_hz=3400.0):
    """Cascaded biquads for narrowband radio speech (steeper than a single stage)."""
    if highpass_hz and highpass_hz > 0:
        hp = _biquad_coeffs('highpass', highpass_hz, rate)
        samples = _biquad_filter(_biquad_filter(samples, hp), hp)
    if lowpass_hz and lowpass_hz > 0:
        lp = _biquad_coeffs('lowpass', lowpass_hz, rate)
        samples = _biquad_filter(_biquad_filter(samples, lp), lp)
    return samples

def noise_gate(samples, rate, threshold_dbfs=-42.0, attack_ms=5.0, release_ms=80.0, hold_ms=40.0):
    """Suppress hiss in pauses; open quickly on speech, release slowly after hold."""
    if threshold_dbfs is None or threshold_dbfs <= -90:
        return samples
    threshold = (10 ** (threshold_dbfs / 20.0)) * 32768.0
    frame = max(1, int(rate * 0.01))  # 10 ms envelope frames
    attack = math.exp(-1.0 / max(1.0, rate * attack_ms / 1000.0))
    release = math.exp(-1.0 / max(1.0, rate * release_ms / 1000.0))
    hold_samples = int(rate * hold_ms / 1000.0)
    out = np.empty_like(samples)
    gain = 0.0
    hold = 0
    env = 0.0
    for start in range(0, len(samples), frame):
        chunk = samples[start:start + frame]
        level = float(np.sqrt(np.mean(chunk * chunk))) if len(chunk) else 0.0
        # Smooth the detector so brief clicks do not chatter the gate.
        env = level if level > env else env * release + level * (1.0 - release)
        open_gate = env >= threshold
        if open_gate:
            hold = hold_samples
        elif hold > 0:
            hold -= len(chunk)
            open_gate = True
        target = 1.0 if open_gate else 0.0
        for i, sample in enumerate(chunk):
            if target > gain:
                gain = target + (gain - target) * attack
            else:
                gain = target + (gain - target) * release
            out[start + i] = sample * gain
    return out


class UplinkResampler:
    def __init__(self):
        self.stream = soxr.ResampleStream(48000, 16000, 1, dtype='float32', quality='HQ')
        self.pending = bytearray()

    def feed(self, data, final=False):
        samples = np.frombuffer(data, dtype='<i2').astype(np.float32)
        self.pending.extend(pcm16(self.stream.resample_chunk(samples, last=final)))
        packets = []
        while len(self.pending) >= 640:
            packets.append(bytes(self.pending[:640]))
            del self.pending[:640]
        if final and self.pending:
            packets.append(bytes(self.pending).ljust(640, b'\0'))
            self.pending.clear()
        return packets


def write_wav(path, data, rate):
    with wave.open(str(path), 'wb') as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(data)


def read_wav(path):
    with wave.open(str(path), 'rb') as wav:
        if wav.getnchannels() != 1 or wav.getsampwidth() != 2 or wav.getcomptype() != 'NONE':
            raise ValueError('Replay requires a mono 16-bit PCM WAV')
        if wav.getnframes() > wav.getframerate() * 60:
            raise ValueError('Replay WAV must be at most 60 seconds')
        return wav.readframes(wav.getnframes()), wav.getframerate()


class Segmenter:
    """WebRTC speech classification plus energy gate, onset debounce and pre-roll."""
    def __init__(self, settings):
        self.settings = settings
        self.vad = webrtcvad.Vad(2)
        self.reset()

    def reset(self):
        self.pre = deque(maxlen=15)  # 300 ms
        self.votes = deque(maxlen=8)
        self.active = False
        self.silence = self.frames = 0

    def is_speech(self, frame):
        if len(frame) != FRAME_SAMPLES * 2:
            raise ValueError('Expected a 20 ms 48 kHz PCM16 frame')
        samples = np.frombuffer(frame, dtype='<i2').astype(np.float64)
        dbfs = 20 * math.log10(max(float(np.sqrt(np.mean(samples ** 2))) / 32768, 1e-12))
        return dbfs >= self.settings.vad_min_dbfs and self.vad.is_speech(frame, RATE)

    def feed(self, frame, speech=None):
        if len(frame) != FRAME_SAMPLES * 2:
            raise ValueError('Expected a 20 ms 48 kHz PCM16 frame')
        if speech is None:
            speech = self.is_speech(frame)
        if not self.active:
            self.pre.append(frame)
            self.votes.append(bool(speech))
            if len(self.votes) == 8 and sum(self.votes) >= 5:
                self.active = True
                self.frames = len(self.pre)
                return 'start', list(self.pre)
            return None, []
        self.frames += 1
        self.silence = 0 if speech else self.silence + 1
        reason = None
        if self.frames * 0.02 >= self.settings.max_input_seconds:
            reason = 'limit'
        elif self.silence * 0.02 >= self.settings.silence_seconds:
            reason = 'end'
        if reason:
            self.reset()
            return reason, [frame]
        return 'chunk', [frame]


class Capture:
    """Microphone frames are stored by the audio callback thread itself.

    The old path asked the asyncio loop to enqueue each 20 ms frame into a
    250-frame (5 second) queue. If the loop was busy connecting to the cloud,
    those scheduled callbacks piled up and the queue overflowed, which discarded
    the turn. A deque append from the PortAudio thread does not wait for the
    event loop, so a slow reconnect cannot fill a small queue and drop speech.
    """
    def __init__(self):
        self.frames = deque()
        self.accepting = True
        self.error = None
        self.generation = 0
        self.stream = None

    def set_accepting(self, value):
        self.accepting = value
        self.generation += 1
        self.drain_nowait()
        self.error = None

    def drain_nowait(self):
        frames = []
        while self.frames:
            try:
                frames.append(self.frames.popleft())
            except IndexError:
                break
        return frames

    def open(self):
        self.guard = ConnectionGuard()

        def callback(indata, frames, timing, status):
            if not self.accepting:
                return
            # Keep the audio even if PortAudio reports a status. A status used to
            # become a fatal error and throw the turn away.
            self.frames.append(bytes(indata))

        self.stream = sd.RawInputStream(device=audio_device('input'), channels=1, samplerate=RATE,
                                        dtype='int16', blocksize=FRAME_SAMPLES, callback=callback)
        self.stream.start()
        return self

    async def read(self):
        self.guard.check()
        deadline = asyncio.get_running_loop().time() + 2
        while True:
            try:
                return self.frames.popleft()
            except IndexError:
                pass
            if self.error:
                raise self.error
            if asyncio.get_running_loop().time() >= deadline:
                raise TimeoutError()
            await asyncio.sleep(0.005)

    def close(self):
        self.set_accepting(False)
        if self.stream:
            stream, self.stream = self.stream, None
            try:
                stream.abort()
            except sd.PortAudioError:
                pass  # Device removal can already have stopped the stream.
            finally:
                stream.close()
