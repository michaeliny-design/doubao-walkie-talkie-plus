import asyncio
import contextlib
import json
import sys
import time
import uuid

import numpy as np
from aioc import device
from aioc.config import inspect

from .audio import (Capture, Segmenter, UplinkResampler, noise_gate, radio_bandpass,
                    read_wav, resample, write_wav)
from .cloud import RealtimeClient
from .wake import WakeGate


class InputTooLong(RuntimeError):
    pass


def is_fatal_run_error(exc, once=False):
    """Timeouts and ordinary turn errors recover; device loss and transmit failures stop the run."""
    if once:
        return True
    if isinstance(exc, device.DeviceDisconnected):
        return True
    if 'Transmit failed' in str(exc):
        return True
    # TimeoutError is an OSError subclass, but a missed cloud reply is not a device failure.
    if isinstance(exc, OSError) and not isinstance(exc, TimeoutError):
        return True
    return False


def verify_radio():
    inventory = device.inventory()
    if len(inventory['serial_devices']) != 1:
        raise ValueError('This version requires exactly one connected AIOC')
    device.audio_device('input')
    device.audio_device('output')
    configuration = inspect(inventory['serial_devices'][0]['serial'])
    if configuration['auto_ptt'] or not configuration['serial_ptt']:
        raise ValueError('AIOC needs serial PTT with AutoPTT disabled. Run aioc config --serial-ptt first.')
    return dict(devices=inventory, configuration=configuration)


def prepare_transmission(reply, settings):
    """Keep a complete sentence if possible; record a hard cut explicitly otherwise."""
    limit = int(settings.max_reply_seconds * 24000) * 2
    cut = len(reply.audio)
    truncated = cut > limit
    if truncated:
        endings = [end for end in reply.sentence_ends if 0 < end <= limit]
        cut = max(endings) if endings else limit
    data = resample(bytes(reply.audio[:cut]), 24000, 48000)
    samples = np.frombuffer(data, dtype='<i2').astype(np.float64)
    # Narrowband radio path: drop rumble/hiss outside the speech band, then gate pauses.
    samples = radio_bandpass(samples, 48000,
                             getattr(settings, 'tx_highpass_hz', 300),
                             getattr(settings, 'tx_lowpass_hz', 3400))
    samples *= settings.tx_gain
    samples = noise_gate(samples, 48000, getattr(settings, 'tx_noise_gate_dbfs', -42))
    # Short ramps suppress keying clicks and make any hard cutoff less abrupt.
    ramp = min(480, len(samples) // 2)
    if ramp:
        samples[:ramp] *= np.linspace(0, 1, ramp)
        samples[-ramp:] *= np.linspace(1, 0, ramp)
    lead = int(getattr(settings, 'tx_lead_in_seconds', 0) * 48000)
    if lead > 0:
        samples = np.concatenate([np.zeros(lead, dtype=np.float64), samples])
    data = np.clip(np.rint(samples), -32768, 32767).astype('<i2').tobytes()
    return data, truncated


async def transmit_file(path, seconds, turn):
    """Isolated CLI process: cancellation never leaves a background thread keying PTT."""
    process = await asyncio.create_subprocess_exec(
        sys.executable, '-m', 'aioc.cli', '--json', 'transmit', str(path), '--gain', '1',
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        turn.data['transmission'] = 'in_progress'
        turn.save()
        turn.event('transmit_started', pid=process.pid, seconds=seconds)
        stdout, stderr = await asyncio.wait_for(process.communicate(), seconds + 5)
        if process.returncode:
            raise RuntimeError(f'Transmit failed: {stderr.decode(errors="replace").strip()}')
        report = json.loads(stdout)
        if not report.get('ok') or report['result'].get('ptt') != 'released':
            raise RuntimeError('Transmit did not confirm PTT release')
        turn.event('transmit_finished', result=report['result'])
        return report['result']
    finally:
        if process.returncode is None:
            process.terminate()
            try:
                await asyncio.wait_for(process.communicate(), 2)
            except asyncio.TimeoutError:
                process.kill()
                await process.communicate()
        if process.returncode != 0:
            # Also retry release after ordinary failures and cancellation.
            release = await asyncio.create_subprocess_exec(
                sys.executable, '-m', 'aioc.cli', '--json', 'release',
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            try:
                _, error = await asyncio.wait_for(release.communicate(), 3)
                if release.returncode:
                    turn.event('ptt_release_failed', error=error.decode(errors='replace'))
            except asyncio.TimeoutError:
                release.kill()
                await release.communicate()
                turn.event('ptt_release_failed', error='Release timed out; disconnect AIOC if transmitting')


class Engine:
    def __init__(self, settings, journal, client=None):
        self.settings, self.journal = settings, journal
        self.client = client or RealtimeClient(settings, journal)
        self.gate = WakeGate(settings)
        self._follow_up_pending = False
        # Clients check the gate as soon as ASR is final, to skip/stop the cloud reply.
        self.client.gate = self.gate
        self.conversation_id = uuid.uuid4().hex
        self.reset_requested = False
        self.last_activity = time.monotonic()
        self._pending_frames = []

    def _client_ready(self):
        """True when the active backend already has a session, not just the router wrapper."""
        client = self.client
        backends = getattr(client, 'clients', None)
        active = getattr(client, 'active', None)
        if backends is not None and active in backends:
            return getattr(backends[active], 'ws', None) is not None
        return getattr(client, 'ws', None) is not None

    async def _pump(self, capture, awaitable):
        """Keep reading capture while a cloud call runs, so the queue cannot overflow."""
        task = asyncio.ensure_future(awaitable)
        buffered = []
        try:
            while not task.done():
                try:
                    buffered.append(await asyncio.wait_for(capture.read(), 0.05))
                except TimeoutError:
                    pass
            await task
            drain = getattr(capture, 'drain_nowait', None)
            if drain is not None:
                buffered.extend(drain())
            return buffered
        except BaseException:
            if not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            raise

    async def reset(self, reason):
        await self.client.close(reset=True)
        self.conversation_id = uuid.uuid4().hex
        self.reset_requested = False
        self.last_activity = time.monotonic()
        self.journal.emit('context_reset', reason=reason, conversation_id=self.conversation_id)

    async def _prepare_turn(self, turn):
        await self.connect()
        await self.client.begin(turn)

    async def connect(self):
        if self._client_ready():
            return
        for attempt in range(5):
            try:
                await self.client.open()
                return
            except Exception as exc:
                self.journal.emit('connect_failed', attempt=attempt + 1, error=self.settings.redact(exc))
                response = getattr(exc, 'response', None)
                if getattr(response, 'status_code', None) in (400, 401, 403) or attempt == 4:
                    raise
                await asyncio.sleep(min(2 ** attempt, 10))

    async def upload(self, turn, converter, frames, final=False, record_rx=True):
        for frame in frames:
            if record_rx:
                turn.audio('rx', frame)
            for packet in converter.feed(frame):
                turn.audio('uplink', packet)
                await self.client.send_audio(packet)
        if final:
            for packet in converter.feed(b'', final=True):
                turn.audio('uplink', packet)
                await self.client.send_audio(packet)

    async def respond(self, turn, transmit):
        turn.data['status'] = 'waiting_reply'
        turn.save()
        turn.event('waiting_reply')
        reply = await self.client.finish_input()
        # Safety net: whatever the backend did, never key PTT without the wake word.
        ignored = getattr(reply, 'ignored', False) or reply.turn.data.get('wake_word') == 'missing'
        if not ignored and 'wake_word' not in reply.turn.data:
            ignored = not self.gate(reply.turn.data.get('user_text', ''), reply.turn)
        if ignored:
            reason = getattr(reply, 'ignored_reason', None)
            if reason == 'empty_transcript' or not (turn.data.get('user_text') or '').strip():
                turn.data['transmission'] = 'skipped_empty_transcript'
                turn.finish('ignored_empty_transcript')
                self.journal.emit('ignored_empty_transcript', turn.turn_id)
                return
            turn.data['transmission'] = 'skipped_no_wake_word'
            turn.finish('ignored_no_wake_word')
            self.journal.emit('ignored_no_wake_word', turn.turn_id,
                              text=turn.data.get('user_text', ''), wake_word=self.gate.word)
            return
        data, truncated = prepare_transmission(reply, self.settings)
        path = turn.path / 'tx.wav'
        write_wav(path, data, 48000)
        turn.data['files']['tx'] = path.name
        turn.data.update(reply_truncated=truncated, tx_gain=self.settings.tx_gain,
                         tx_seconds=len(data) / 96000, generated_seconds=len(reply.audio) / 48000)
        turn.save()
        if transmit:
            if hasattr(self, 'guard'):
                self.guard.check()
            result = await transmit_file(path, len(data) / 96000, turn)
            turn.data['transmission'] = 'completed_with_underflow' if result['underflows'] else 'completed'
            if truncated:
                turn.data['transmission'] += '_truncated'
            # Start the follow-up clock when we are listening again, not here:
            # a reconnect before listening would otherwise eat into the 30 seconds.
            self._follow_up_pending = True
        else:
            turn.data['transmission'] = 'not_requested'
        turn.finish('completed')
        if truncated or not transmit:
            # Do not let subsequent replies presume the listener heard unplayed text.
            await self.reset('reply_truncated' if truncated else 'reply_not_transmitted')
        self.last_activity = time.monotonic()

    async def replay(self, path, transmit=False):
        pcm, rate = read_wav(path)
        if not pcm:
            raise ValueError('Empty WAV')
        if transmit:
            verify_radio()
        if rate != 48000:
            pcm = resample(pcm, rate, 48000)
        if len(pcm) / 96000 > self.settings.max_input_seconds:
            raise ValueError('Replay exceeds configured max input duration')
        turn = self.journal.new_turn(self.conversation_id)
        converter = UplinkResampler()
        try:
            turn.audio('rx', pcm)
            await self.connect()
            await self.client.begin(turn)
            await self.upload(turn, converter, [pcm], final=True, record_rx=False)
            turn.event('input_ended', reason='file_complete')
            await self.respond(turn, transmit)
        except BaseException as exc:
            if turn.streams:
                if turn.data['transmission'] == 'in_progress':
                    turn.data['transmission'] = 'failed_or_interrupted'
                turn.finish('interrupted' if isinstance(exc, asyncio.CancelledError) else 'failed', str(exc))
            raise
        finally:
            await self.client.close()

    async def run(self, once=False):
        verify_radio()
        capture = Capture()
        segmenter = Segmenter(self.settings)
        turn = None
        try:
            await self.connect()
            capture.open()
            self.guard = capture.guard
            self.journal.emit('listening')
            while True:
                if not turn and (self.reset_requested or time.monotonic() - self.last_activity > self.settings.idle_reset_seconds):
                    async def reset_and_connect():
                        await self.reset('requested' if self.reset_requested else 'idle_timeout')
                        await self.connect()
                    self._pending_frames.extend(await self._pump(capture, reset_and_connect()))
                try:
                    if self._pending_frames:
                        frame = self._pending_frames.pop(0)
                    else:
                        frame = await capture.read()
                    kind, frames = segmenter.feed(frame)
                    if kind == 'start':
                        turn = self.journal.new_turn(self.conversation_id)
                        converter = UplinkResampler()
                        for chunk in frames:
                            turn.audio('rx', chunk)
                        extra = await self._pump(capture, self._prepare_turn(turn))
                        await self.upload(turn, converter, frames, final=False, record_rx=False)
                        frames = []
                        ended_in_buffer = False
                        for extra_frame in extra:
                            if ended_in_buffer:
                                # Speech after this utterance ended while we were connecting.
                                # Keep it for the next turn instead of throwing it away.
                                self._pending_frames.append(extra_frame)
                                continue
                            more_kind, more_frames = segmenter.feed(extra_frame)
                            frames.extend(more_frames)
                            if more_kind in ('end', 'limit'):
                                kind = more_kind
                                ended_in_buffer = True
                    if turn and frames:
                        extra_upload = await self._pump(
                            capture,
                            self.upload(turn, converter, frames, final=kind == 'end', record_rx=True))
                        if extra_upload:
                            self._pending_frames.extend(extra_upload)
                    if kind == 'limit':
                        raise InputTooLong('Input exceeded duration limit; waiting for quiet before listening again')
                    if kind == 'end':
                        turn.event('input_ended', reason='silence')
                        # Keep audio already captured before we stop listening for the reply.
                        self._pending_frames.extend(capture.drain_nowait())
                        capture.set_accepting(False)
                        self.journal.emit('input_paused', reason='waiting_and_transmitting')
                        await self.respond(turn, transmit=True)
                        turn = None
                        if once:
                            return
                        await asyncio.sleep(self.settings.guard_seconds)
                        capture.set_accepting(True)
                        if not self._client_ready():
                            self._pending_frames.extend(await self._pump(capture, self.connect()))
                        if self._follow_up_pending:
                            self._follow_up_pending = False
                            self.gate.open_follow_up()
                            self.journal.emit('follow_up_opened', seconds=self.gate.follow_up_seconds)
                        self.journal.emit('listening')
                except Exception as exc:
                    capture.set_accepting(False)
                    if turn:
                        if turn.data['transmission'] == 'in_progress':
                            turn.data['transmission'] = 'failed_or_interrupted'
                        turn.finish('failed', str(exc))
                        turn = None
                    self.journal.emit('recovering', error=self.settings.redact(exc))
                    await self.reset('turn_or_device_error')
                    if is_fatal_run_error(exc, once=once):
                        raise
                    segmenter.reset()
                    capture.close()
                    await asyncio.sleep(1)
                    self.guard.check()
                    verify_radio()
                    await self.connect()
                    capture = Capture().open()
                    if isinstance(exc, InputTooLong):
                        self.journal.emit('waiting_for_channel_silence')
                        quiet = 0
                        while quiet * 0.02 < self.settings.silence_seconds:
                            quiet = 0 if segmenter.is_speech(await capture.read()) else quiet + 1
                    if self._follow_up_pending:
                        self._follow_up_pending = False
                        self.gate.open_follow_up()
                        self.journal.emit('follow_up_opened', seconds=self.gate.follow_up_seconds)
                    self.journal.emit('listening')
        finally:
            capture.close()
            if turn and turn.streams:
                if turn.data['transmission'] == 'in_progress':
                    turn.data['transmission'] = 'failed_or_interrupted'
                turn.finish('interrupted')
            await self.client.close()


async def listen_only(settings, journal, seconds):
    """Local receive/VAD smoke test; neither cloud upload nor transmission."""
    capture = Capture().open()
    segmenter = Segmenter(settings)
    turn = None
    deadline = time.monotonic() + seconds
    try:
        journal.emit('listening', cloud=False, transmit=False)
        while time.monotonic() < deadline:
            frame = await capture.read()
            kind, frames = segmenter.feed(frame)
            if kind == 'start':
                turn = journal.new_turn('listen-only')
            if turn:
                for chunk in frames:
                    turn.audio('rx', chunk)
                if kind in ('end', 'limit'):
                    turn.finish('captured_only')
                    turn = None
    finally:
        capture.close()
        if turn:
            turn.finish('captured_partial')
