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
