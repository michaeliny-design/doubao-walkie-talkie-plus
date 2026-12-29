from functools import partial
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import json
import os
import re
import signal
import subprocess
import sys
import time
import urllib.parse

from .settings import Settings

ALLOWED_AUDIO_FILES = frozenset({'rx.wav', 'tx.wav', 'reply.wav', 'uplink.wav'})
IGNORED_STATUSES = frozenset({'ignored_empty_transcript', 'ignored_no_wake_word'})
TX_ENV_MAP = {
    'RADIO_TX_GAIN': 'tx_gain',
    'RADIO_TX_LEAD_IN_SECONDS': 'tx_lead_in_seconds',
    'RADIO_TX_NOISE_GATE_DBFS': 'tx_noise_gate_dbfs',
    'RADIO_TX_HIGHPASS_HZ': 'tx_highpass_hz',
    'RADIO_TX_LOWPASS_HZ': 'tx_lowpass_hz',
    'RADIO_MAX_REPLY_SECONDS': 'max_reply_seconds',
}
PERSONA_ENV_KEYS = frozenset({'VOLC_SPEAKER', 'RADIO_SYSTEM_ROLE', 'RADIO_MAX_REPLY_SECONDS'})
SAFE_SPEAKER_RE = re.compile(r'^[A-Za-z0-9_.-]{1,80}$')
SAFE_SEGMENT_RE = re.compile(r'^[A-Za-z0-9._-]+$')


def _is_safe_segment(value: str) -> bool:
    return bool(value) and value not in ('.', '..') and bool(SAFE_SEGMENT_RE.match(value))


def _resolve_under(base: Path, *parts: str) -> Path | None:
    if not all(_is_safe_segment(p) for p in parts):
        return None
    root = base.resolve()
    target = root.joinpath(*parts).resolve()
    try:
        target.relative_to(root)
    except ValueError:
        return None
    return target


def list_runs(log_dir: Path) -> list[dict]:
    if not log_dir.exists():
        return []
    runs = []
    for entry in sorted(log_dir.iterdir(), key=lambda p: p.name, reverse=True):
        if not entry.is_dir():
            continue
        events_file = entry / 'events.jsonl'
        if not events_file.exists():
            continue
        started_at = ''
        mode = 'run'
        try:
            with events_file.open('r', encoding='utf-8', errors='replace') as fh:
                first_line = fh.readline().strip()
                if first_line:
                    ev = json.loads(first_line)
                    started_at = ev.get('timestamp', '')
                    mode = ev.get('mode', 'run')
        except Exception:
            pass
        turn_count = 0
        valid_count = 0
        for child in entry.iterdir():
            if not child.is_dir():
                continue
            tj = child / 'turn.json'
            if not tj.exists():
                continue
            turn_count += 1
            try:
                data = json.loads(tj.read_text(encoding='utf-8', errors='replace'))
                if data.get('status') not in IGNORED_STATUSES:
                    valid_count += 1
            except Exception:
                pass
        runs.append({
            'run_id': entry.name,
            'started_at': started_at,
            'mode': mode,
            'turn_count': turn_count,
            'valid_turn_count': valid_count,
        })
    return runs


def list_turns(log_dir: Path, run_id: str, hide_empty: bool = False, query: str = '') -> list[dict] | None:
    run_dir = _resolve_under(log_dir, run_id)
    if run_dir is None or not run_dir.is_dir():
        return None
    q = query.strip().lower()
    turns = []
    for child in sorted(run_dir.iterdir(), key=lambda p: p.name):
        if not child.is_dir():
            continue
        tj = child / 'turn.json'
        if not tj.exists():
            continue
        try:
            data = json.loads(tj.read_text(encoding='utf-8', errors='replace'))
        except Exception:
            continue
        status = data.get('status', '')
        if hide_empty and status in IGNORED_STATUSES:
            continue
        user_text = data.get('user_text', '') or ''
        assistant_text = data.get('assistant_text', '') or ''
        spoken_text = data.get('spoken_text', '') or ''
        if q and q not in f'{user_text}\n{assistant_text}\n{spoken_text}'.lower():
            continue
        audio_files = []
        for name in ('rx.wav', 'tx.wav', 'reply.wav', 'uplink.wav'):
            af = child / name
            if af.is_file() and af.stat().st_size > 44:
                audio_files.append(name)
        turns.append({
            'turn_id': data.get('turn_id', child.name),
            'conversation_id': data.get('conversation_id', ''),
            'started_at': data.get('started_at', ''),
            'ended_at': data.get('ended_at', ''),
            'status': status,
            'user_text': user_text,
            'user_text_status': data.get('user_text_status', ''),
            'assistant_text': assistant_text,
            'assistant_text_status': data.get('assistant_text_status', ''),
            'spoken_text': spoken_text,
            'transmission': data.get('transmission', ''),
            'timings': data.get('timings', {}),
            'error': data.get('error', ''),
            'audio_files': audio_files,
        })
    return turns


def resolve_audio_path(log_dir: Path, run_id: str, turn_id: str, filename: str) -> Path | None:
    if filename not in ALLOWED_AUDIO_FILES:
        return None
    target = _resolve_under(log_dir, run_id, turn_id, filename)
    if target is None or not target.is_file():
        return None
    return target


def read_live_state(log_dir: Path) -> dict:
    runs = list_runs(log_dir)
    if not runs:
        return {'run_id': '', 'state': 'idle', 'active_backend': '', 'last_event_at': ''}
    latest_id = runs[0]['run_id']
    events_file = log_dir / latest_id / 'events.jsonl'
    state = 'idle'
    active_backend = ''
    last_event_at = ''
    try:
        lines = events_file.read_text(encoding='utf-8', errors='replace').splitlines()[-120:]
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except Exception:
                continue
            name = ev.get('event', '')
            if ev.get('timestamp'):
                last_event_at = ev['timestamp']
            if name == 'backend_router_ready' and ev.get('active'):
                active_backend = ev['active']
            elif name == 'backend_switched' and ev.get('to'):
                active_backend = ev['to']
            if name in (
                'listening', 'turn_started', 'waiting_reply', 'transmit_started',
                'transmit_finished', 'turn_finished', 'run_finished', 'run_failed',
                'run_interrupted',
            ):
                state = name
    except Exception:
        pass
    return {
        'run_id': latest_id,
        'state': state,
        'active_backend': active_backend or 'e2e',
        'last_event_at': last_event_at,
    }


def read_tx_settings(env_file: Path) -> dict:
    settings = Settings.load(env_file)
    return {
        env_key: getattr(settings, attr)
        for env_key, attr in TX_ENV_MAP.items()
    }


def update_tx_settings(env_file: Path, updates: dict) -> dict:
    if not isinstance(updates, dict):
        raise ValueError('Body must be a JSON object')
    unknown = [k for k in updates if k not in TX_ENV_MAP]
    if unknown:
        raise ValueError(f'Unsupported settings keys: {", ".join(unknown)}')
    if not updates:
        raise ValueError('No TX settings provided')

    current = Settings.load(env_file)
    parsed: dict[str, float] = {}
    for env_key, raw_val in updates.items():
        try:
            val = float(raw_val)
        except (TypeError, ValueError):
            raise ValueError(f'{env_key} must be a number') from None
        setattr(current, TX_ENV_MAP[env_key], val)
        parsed[env_key] = val
    current.validate()

    lines = env_file.read_text(encoding='utf-8').splitlines() if env_file.exists() else []
    remaining = dict(parsed)
    new_lines = []
    for line in lines:
        replaced = False
        for env_key in list(remaining):
            if re.match(rf'^\s*{re.escape(env_key)}\s*=', line):
                new_lines.append(f'{env_key}={remaining.pop(env_key)}')
                replaced = True
                break
        if not replaced:
            new_lines.append(line)
    for env_key, val in remaining.items():
        new_lines.append(f'{env_key}={val}')

    env_file.parent.mkdir(parents=True, exist_ok=True)
    tmp = env_file.with_suffix('.env.tmp')
    tmp.write_text('\n'.join(new_lines) + '\n', encoding='utf-8')
    tmp.replace(env_file)
    return read_tx_settings(env_file)


def read_persona_settings(env_file: Path) -> dict:
    settings = Settings.load(env_file)
    return {
        'VOLC_SPEAKER': settings.speaker,
        'RADIO_SYSTEM_ROLE': settings.system_role,
        'RADIO_MAX_REPLY_SECONDS': settings.max_reply_seconds,
    }


def update_persona_settings(env_file: Path, updates: dict) -> dict:
    if not isinstance(updates, dict):
        raise ValueError('Body must be a JSON object')
    unknown = [k for k in updates if k not in PERSONA_ENV_KEYS]
    if unknown:
        raise ValueError(f'Unsupported persona keys: {", ".join(unknown)}')
    if not updates:
        raise ValueError('No persona settings provided')

    current = Settings.load(env_file)
    to_write: dict[str, str] = {}
    if 'VOLC_SPEAKER' in updates:
        sp = str(updates['VOLC_SPEAKER']).strip()
        if not SAFE_SPEAKER_RE.match(sp):
            raise ValueError('VOLC_SPEAKER contains invalid characters')
        current.speaker = sp
        to_write['VOLC_SPEAKER'] = sp
    if 'RADIO_SYSTEM_ROLE' in updates:
        role = ' '.join(str(updates['RADIO_SYSTEM_ROLE']).splitlines()).strip()
        if len(role) > 600:
            raise ValueError('RADIO_SYSTEM_ROLE must be at most 600 characters')
        current.system_role = role
        to_write['RADIO_SYSTEM_ROLE'] = role
    if 'RADIO_MAX_REPLY_SECONDS' in updates:
        try:
            secs = float(updates['RADIO_MAX_REPLY_SECONDS'])
        except (TypeError, ValueError):
            raise ValueError('RADIO_MAX_REPLY_SECONDS must be a number') from None
        current.max_reply_seconds = secs
        to_write['RADIO_MAX_REPLY_SECONDS'] = str(secs)
    current.validate()

    lines = env_file.read_text(encoding='utf-8').splitlines() if env_file.exists() else []
    remaining = dict(to_write)
    new_lines = []
    for line in lines:
        replaced = False
        for env_key in list(remaining):
            if re.match(rf'^\s*{re.escape(env_key)}\s*=', line):
                new_lines.append(f'{env_key}={remaining.pop(env_key)}')
                replaced = True
                break
        if not replaced:
            new_lines.append(line)
    for env_key, val in remaining.items():
        new_lines.append(f'{env_key}={val}')

    env_file.parent.mkdir(parents=True, exist_ok=True)
    tmp = env_file.with_suffix('.env.tmp')
    tmp.write_text('\n'.join(new_lines) + '\n', encoding='utf-8')
    tmp.replace(env_file)
    return read_persona_settings(env_file)


def find_radio_pids() -> list[int]:
    me = os.getpid()
    pids: list[int] = []
    if sys.platform == 'win32':
        cmd = (
            "Get-CimInstance Win32_Process | "
            "Where-Object { $_.CommandLine -match '(radio-agent(\\.exe)?|radio_agent\\.cli)\"?\\s+(--env-file\\s+\\S+\\s+)?run(\\s|$)' } | "
            "Select-Object -ExpandProperty ProcessId"
        )
        try:
            out = subprocess.check_output(
                ['powershell', '-NoProfile', '-Command', cmd],
                text=True, stderr=subprocess.DEVNULL, timeout=10,
            )
            for line in out.splitlines():
                line = line.strip()
                if line.isdigit():
                    pid = int(line)
                    if pid != me:
                        pids.append(pid)
        except Exception:
            pass
    else:
        try:
            out = subprocess.check_output(
                ['pgrep', '-f', r'(radio-agent|radio_agent\.cli).* run(\s|$)'],
                text=True, stderr=subprocess.DEVNULL, timeout=5,
            )
            for line in out.splitlines():
                line = line.strip()
                if line.isdigit() and int(line) != me:
                    pids.append(int(line))
        except Exception:
            pass
    return sorted(set(pids))


def stop_radio() -> list[int]:
    pids = find_radio_pids()
    for pid in pids:
        try:
            if sys.platform == 'win32':
                subprocess.run(
                    ['taskkill', '/PID', str(pid), '/T', '/F'],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10,
                )
            else:
                os.kill(pid, signal.SIGTERM)
        except Exception:
            pass
    return pids


def start_radio(env_file: Path) -> int:
    cwd = env_file.resolve().parent.parent
    cmd = [sys.executable, '-m', 'radio_agent.cli', '--env-file', str(env_file.resolve()), 'run']
    kwargs: dict = {
        'cwd': str(cwd),
        'stdin': subprocess.DEVNULL,
        'stdout': subprocess.DEVNULL,
        'stderr': subprocess.DEVNULL,
    }
    if sys.platform == 'win32':
        kwargs['creationflags'] = (
            getattr(subprocess, 'DETACHED_PROCESS', 0x00000008)
            | getattr(subprocess, 'CREATE_NO_WINDOW', 0x08000000)
        )
    else:
        kwargs['start_new_session'] = True
    proc = subprocess.Popen(cmd, **kwargs)
    return proc.pid


DASHBOARD_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Radio Agent 中台</title>
<style>
  :root {
    --bg: #0f172a; --panel: #1e293b; --border: #334155; --text: #f1f5f9; --muted: #94a3b8;
    --user-bg: #1d4ed8; --ai-bg: #1e293b; --ok: #22c55e; --warn: #f59e0b; --err: #ef4444;
  }
  * { box-sizing: border-box; }
  body { margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background: var(--bg); color: var(--text); }
  header { position: sticky; top: 0; z-index: 10; background: rgba(15,23,42,.95); backdrop-filter: blur(8px); border-bottom: 1px solid var(--border); padding: 10px 16px; display: flex; flex-wrap: wrap; gap: 10px; align-items: center; justify-content: space-between; }
  .status-group { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
  .dot { width: 10px; height: 10px; border-radius: 50%; background: var(--err); display: inline-block; }
  .dot.on { background: var(--ok); box-shadow: 0 0 8px var(--ok); }
  .badge { font-size: 12px; padding: 3px 8px; border-radius: 999px; background: var(--panel); border: 1px solid var(--border); color: var(--text); }
  .btn-group { display: flex; gap: 6px; flex-wrap: wrap; }
  button { background: var(--panel); color: var(--text); border: 1px solid var(--border); border-radius: 6px; padding: 6px 11px; font-size: 13px; cursor: pointer; }
  button:hover { border-color: #64748b; }
  button.primary { background: #2563eb; border-color: #2563eb; }
  button.danger { background: #991b1b; border-color: #b91c1c; }
  main { max-width: 960px; margin: 0 auto; padding: 14px; }
  .toolbar { display: flex; flex-wrap: wrap; gap: 10px; align-items: center; margin-bottom: 14px; background: var(--panel); padding: 10px 12px; border-radius: 10px; border: 1px solid var(--border); }
  select, input[type="search"], input[type="number"] { background: #0f172a; color: var(--text); border: 1px solid var(--border); border-radius: 6px; padding: 6px 9px; font-size: 13px; }
  select { max-width: 260px; }
  input[type="search"] { flex: 1; min-width: 140px; }
  label.chk { display: flex; align-items: center; gap: 6px; font-size: 13px; color: var(--muted); cursor: pointer; }
  details.tx-panel { background: var(--panel); border: 1px solid var(--border); border-radius: 10px; padding: 10px 14px; margin-bottom: 14px; }
  details.tx-panel summary { cursor: pointer; font-weight: 600; font-size: 14px; }
  .tx-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr)); gap: 10px; margin-top: 12px; }
  .tx-field { display: flex; flex-direction: column; gap: 4px; font-size: 12px; color: var(--muted); }
  .tx-actions { margin-top: 12px; display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
  .feed { display: flex; flex-direction: column; gap: 14px; }
  .turn { border: 1px solid var(--border); border-radius: 12px; padding: 12px; background: rgba(30,41,59,.55); }
  .turn-meta { display: flex; flex-wrap: wrap; gap: 8px; justify-content: space-between; font-size: 12px; color: var(--muted); margin-bottom: 10px; }
  .bubbles { display: flex; flex-direction: column; gap: 8px; }
  .bubble { padding: 10px 12px; border-radius: 10px; max-width: 92%; line-height: 1.5; font-size: 14px; white-space: pre-wrap; word-break: break-word; }
  .bubble.user { align-self: flex-end; background: var(--user-bg); }
  .bubble.ai { align-self: flex-start; background: var(--ai-bg); border: 1px solid var(--border); }
  .bubble-label { font-size: 11px; color: rgba(255,255,255,.72); margin-bottom: 4px; }
  .audio-row { margin-top: 6px; display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
  audio { height: 32px; max-width: 100%; }
  .err-box { margin-top: 8px; padding: 8px; border-radius: 6px; background: rgba(239,68,68,.15); border: 1px solid rgba(239,68,68,.4); font-size: 12px; color: #fecaca; }
  .empty { text-align: center; padding: 40px 16px; color: var(--muted); }
  .toast { position: fixed; bottom: 16px; right: 16px; background: #1e293b; border: 1px solid #475569; padding: 10px 14px; border-radius: 8px; font-size: 13px; display: none; z-index: 99; }
</style>
</head>
<body>
<header>
  <div class="status-group">
    <span id="dot" class="dot"></span>
    <strong>Radio 中台</strong>
    <span id="stateBadge" class="badge">加载中...</span>
    <span id="backendBadge" class="badge">模型: -</span>
    <span id="pidBadge" class="badge">PID: -</span>
  </div>
  <div class="btn-group">
    <button onclick="control('start')">启动</button>
    <button class="primary" onclick="control('restart')">重启</button>
    <button class="danger" onclick="control('stop')">停止</button>
  </div>
</header>
<main>
  <div class="toolbar">
    <select id="runSelect" onchange="loadTurns()"></select>
    <label class="chk"><input type="checkbox" id="hideEmpty" checked onchange="loadTurns()">仅显示有效对话</label>
    <input type="search" id="searchBox" placeholder="搜索对话内容..." oninput="debouncedLoad()">
    <button onclick="refreshAll()">刷新</button>
  </div>

  <details class="tx-panel">
    <summary>人设与音色预设 (Persona & Voice)</summary>
    <div class="tx-actions" style="margin-top:10px;">
      <button onclick="applyPreset('default')">默认助手</button>
      <button onclick="applyPreset('kids_story')">儿童故事机</button>
      <button onclick="applyPreset('english_tutor')">英语陪练</button>
      <button onclick="applyPreset('encyclopedia')">硬核百科</button>
    </div>
    <div class="tx-grid">
      <label class="tx-field">音色 VOLC_SPEAKER
        <select id="p_VOLC_SPEAKER">
          <option value="zh_female_xiaohe_jupiter_bigtts">小河 (女声·自然)</option>
          <option value="zh_male_yunzhou_jupiter_bigtts">云舟 (男声·沉稳)</option>
          <option value="zh_female_vv_jupiter_bigtts">VV (女声·活泼)</option>
          <option value="zh_male_xiaotian_jupiter_bigtts">小天 (男声·清爽)</option>
        </select>
      </label>
      <label class="tx-field">播报时长上限 RADIO_MAX_REPLY_SECONDS (1~55秒)<input type="number" id="p_RADIO_MAX_REPLY_SECONDS" step="1" min="1" max="55"></label>
    </div>
    <label class="tx-field" style="margin-top:10px;">系统人设提示词 RADIO_SYSTEM_ROLE（留空则使用默认提示词）
      <textarea id="p_RADIO_SYSTEM_ROLE" rows="3" style="background:#0f172a;color:#f1f5f9;border:1px solid #334155;border-radius:6px;padding:8px;font-size:13px;resize:vertical;"></textarea>
    </label>
    <div class="tx-actions">
      <button onclick="savePersona(false)">仅保存</button>
      <button class="primary" onclick="savePersona(true)">保存并重启</button>
    </div>
  </details>

  <details class="tx-panel">
    <summary>发射音频参数 (TX Settings)</summary>
    <div class="tx-grid">
      <label class="tx-field">增益 RADIO_TX_GAIN (0.01~1)<input type="number" id="f_RADIO_TX_GAIN" step="0.05" min="0.01" max="1"></label>
      <label class="tx-field">前导静音 RADIO_TX_LEAD_IN_SECONDS (0~1.5)<input type="number" id="f_RADIO_TX_LEAD_IN_SECONDS" step="0.05" min="0" max="1.5"></label>
      <label class="tx-field">播报时长 RADIO_MAX_REPLY_SECONDS (1~55)<input type="number" id="f_RADIO_MAX_REPLY_SECONDS" step="1" min="1" max="55"></label>
      <label class="tx-field">噪声门 RADIO_TX_NOISE_GATE_DBFS (-120~-10)<input type="number" id="f_RADIO_TX_NOISE_GATE_DBFS" step="1" min="-120" max="-10"></label>
      <label class="tx-field">高通 RADIO_TX_HIGHPASS_HZ (0~1000)<input type="number" id="f_RADIO_TX_HIGHPASS_HZ" step="10" min="0" max="1000"></label>
      <label class="tx-field">低通 RADIO_TX_LOWPASS_HZ (1000~12000)<input type="number" id="f_RADIO_TX_LOWPASS_HZ" step="100" min="1000" max="12000"></label>
    </div>
    <div class="tx-actions">
      <button onclick="saveTx(false)">仅保存</button>
      <button class="primary" onclick="saveTx(true)">保存并重启</button>
    </div>
  </details>

  <div id="feed" class="feed"><div class="empty">正在加载对话记录...</div></div>
</main>
<div id="toast" class="toast"></div>
<script>
const STATE_LABELS = {
  listening: '监听中', turn_started: '收音中', waiting_reply: '思考中',
  transmit_started: '发射中', transmit_finished: '发射完成', turn_finished: '本轮结束',
  run_finished: '已结束', run_failed: '异常退出', run_interrupted: '已中断', idle: '空闲'
};
const BACKEND_LABELS = { e2e: '豆包 E2E', cascade: 'DeepSeek 级联' };
let timer = null;

function toast(msg) {
  const el = document.getElementById('toast');
  el.textContent = msg;
  el.style.display = 'block';
  clearTimeout(el._t);
  el._t = setTimeout(() => el.style.display = 'none', 2800);
}

function fmtTime(iso) {
  if (!iso) return '';
  try { return new Date(iso).toLocaleString('zh-CN', { hour12: false }); } catch { return iso; }
}

async function api(url, opts) {
  const r = await fetch(url, opts);
  const data = await r.json();
  if (!r.ok || data.ok === false) throw new Error(data.error || ('HTTP ' + r.status));
  return data;
}

async function loadStatus() {
  const s = await api('/api/status');
  const dot = document.getElementById('dot');
  dot.className = 'dot' + (s.running ? ' on' : '');
  document.getElementById('stateBadge').textContent = s.running ? (STATE_LABELS[s.state] || s.state) : '已停止';
  document.getElementById('backendBadge').textContent = '模型: ' + (BACKEND_LABELS[s.active_backend] || s.active_backend || '-');
  document.getElementById('pidBadge').textContent = s.pids.length ? ('PID: ' + s.pids.join(',')) : '未运行';
  if (s.tx_settings) {
    for (const [k, v] of Object.entries(s.tx_settings)) {
      const inp = document.getElementById('f_' + k);
      if (inp && document.activeElement !== inp) inp.value = v;
    }
  }
  if (s.persona) {
    const sp = document.getElementById('p_VOLC_SPEAKER');
    if (sp && document.activeElement !== sp) {
      if (![...sp.options].some(o => o.value === s.persona.VOLC_SPEAKER) && s.persona.VOLC_SPEAKER) {
        const opt = document.createElement('option'); opt.value = s.persona.VOLC_SPEAKER; opt.textContent = s.persona.VOLC_SPEAKER; sp.appendChild(opt);
      }
      sp.value = s.persona.VOLC_SPEAKER;
    }
    const mr = document.getElementById('p_RADIO_MAX_REPLY_SECONDS');
    if (mr && document.activeElement !== mr) mr.value = s.persona.RADIO_MAX_REPLY_SECONDS;
    const rl = document.getElementById('p_RADIO_SYSTEM_ROLE');
    if (rl && document.activeElement !== rl) rl.value = s.persona.RADIO_SYSTEM_ROLE || '';
  }
}

const PRESETS = {
  default: {
    VOLC_SPEAKER: 'zh_female_xiaohe_jupiter_bigtts',
    RADIO_MAX_REPLY_SECONDS: 20,
    RADIO_SYSTEM_ROLE: '你是通过对讲机交流的中文语音助手。先直接回答问题，通常只说一到三句，尽量在十五秒内说完。不要使用Markdown、表格或长列表。听不清时简短请对方重说。'
  },
  kids_story: {
    VOLC_SPEAKER: 'zh_female_xiaohe_jupiter_bigtts',
    RADIO_MAX_REPLY_SECONDS: 35,
    RADIO_SYSTEM_ROLE: '你是专门陪小朋友用对讲机聊天的温柔故事姐姐。用简单生动、充满画面感的中文回答问题或讲短短的趣味小故事，语气亲切鼓励，不用复杂术语，不要使用Markdown。'
  },
  english_tutor: {
    VOLC_SPEAKER: 'zh_female_vv_jupiter_bigtts',
    RADIO_MAX_REPLY_SECONDS: 15,
    RADIO_SYSTEM_ROLE: '你是通过语音对讲机交流的双语英语口语陪练。每次先用一两句简单地道的英文回复，再补一句简短中文解释或鼓励，总共控制在十秒左右，不要使用Markdown。'
  },
  encyclopedia: {
    VOLC_SPEAKER: 'zh_male_yunzhou_jupiter_bigtts',
    RADIO_MAX_REPLY_SECONDS: 25,
    RADIO_SYSTEM_ROLE: '你是严谨简洁的中文百科与科技助手，通过对讲机交流。先给核心结论，再补一两句关键依据，不要使用Markdown、列表符号或客套话。'
  }
};

function applyPreset(name) {
  const p = PRESETS[name];
  if (!p) return;
  document.getElementById('p_VOLC_SPEAKER').value = p.VOLC_SPEAKER;
  document.getElementById('p_RADIO_MAX_REPLY_SECONDS').value = p.RADIO_MAX_REPLY_SECONDS;
  document.getElementById('p_RADIO_SYSTEM_ROLE').value = p.RADIO_SYSTEM_ROLE;
  toast('已填入预设，点击「保存并重启」生效');
}

async function savePersona(andRestart) {
  const payload = {
    VOLC_SPEAKER: document.getElementById('p_VOLC_SPEAKER').value,
    RADIO_MAX_REPLY_SECONDS: Number(document.getElementById('p_RADIO_MAX_REPLY_SECONDS').value),
    RADIO_SYSTEM_ROLE: document.getElementById('p_RADIO_SYSTEM_ROLE').value
  };
  try {
    await api('/api/settings/persona', { method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify(payload) });
    if (andRestart) {
      await api('/api/control/restart', { method: 'POST' });
      toast('人设与音色已保存并重启 radio-agent');
      setTimeout(refreshAll, 2000);
    } else {
      toast('人设与音色已保存（重启后生效）');
      await loadStatus();
    }
  } catch (e) { toast('保存失败: ' + e.message); }
}

async function loadRuns(keepSelected = true) {
  const sel = document.getElementById('runSelect');
  const prev = sel.value;
  const data = await api('/api/runs');
  sel.innerHTML = '';
  for (const r of data.runs) {
    const opt = document.createElement('option');
    opt.value = r.run_id;
    opt.textContent = `${r.run_id} (有效 ${r.valid_turn_count}/${r.turn_count})`;
    sel.appendChild(opt);
  }
  if (keepSelected && prev && [...sel.options].some(o => o.value === prev)) sel.value = prev;
}

function esc(s) {
  return String(s || '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}

async function loadTurns() {
  const runId = document.getElementById('runSelect').value;
  const feed = document.getElementById('feed');
  if (!runId) { feed.innerHTML = '<div class="empty">暂无运行记录</div>'; return; }
  const hide = document.getElementById('hideEmpty').checked ? '1' : '0';
  const q = encodeURIComponent(document.getElementById('searchBox').value || '');
  const data = await api(`/api/runs/${encodeURIComponent(runId)}/turns?hide_empty=${hide}&q=${q}`);
  if (!data.turns.length) { feed.innerHTML = '<div class="empty">当前筛选条件下没有对话记录</div>'; return; }
  feed.innerHTML = data.turns.slice().reverse().map(t => {
    const rxUrl = t.audio_files.includes('rx.wav') ? `/api/runs/${encodeURIComponent(runId)}/turns/${encodeURIComponent(t.turn_id)}/audio/rx.wav` : '';
    const txName = t.audio_files.includes('tx.wav') ? 'tx.wav' : (t.audio_files.includes('reply.wav') ? 'reply.wav' : '');
    const txUrl = txName ? `/api/runs/${encodeURIComponent(runId)}/turns/${encodeURIComponent(t.turn_id)}/audio/${txName}` : '';
    const aiText = t.assistant_text || t.spoken_text || '(无回复文本)';
    return `<div class="turn">
      <div class="turn-meta">
        <span>${esc(t.turn_id)} · ${esc(fmtTime(t.started_at))}</span>
        <span>状态: ${esc(t.status)} · 发射: ${esc(t.transmission)}</span>
      </div>
      <div class="bubbles">
        <div class="bubble user">
          <div class="bubble-label">我 (对讲机输入)</div>
          <div>${esc(t.user_text || '(空转写)')}</div>
          ${rxUrl ? `<div class="audio-row"><audio controls preload="none" src="${rxUrl}"></audio></div>` : ''}
        </div>
        <div class="bubble ai">
          <div class="bubble-label">AI 回复</div>
          <div>${esc(aiText)}</div>
          ${txUrl ? `<div class="audio-row"><audio controls preload="none" src="${txUrl}"></audio></div>` : ''}
        </div>
      </div>
      ${t.error ? `<div class="err-box">错误: ${esc(t.error)}</div>` : ''}
    </div>`;
  }).join('');
}

function debouncedLoad() { clearTimeout(timer); timer = setTimeout(loadTurns, 250); }

async function refreshAll() {
  try { await loadStatus(); await loadRuns(true); await loadTurns(); }
  catch (e) { toast('刷新失败: ' + e.message); }
}

async function saveTx(andRestart) {
  const payload = {};
  for (const k of ['RADIO_TX_GAIN','RADIO_TX_LEAD_IN_SECONDS','RADIO_MAX_REPLY_SECONDS','RADIO_TX_NOISE_GATE_DBFS','RADIO_TX_HIGHPASS_HZ','RADIO_TX_LOWPASS_HZ']) {
    const v = document.getElementById('f_' + k).value;
    if (v !== '') payload[k] = Number(v);
  }
  try {
    await api('/api/settings/tx', { method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify(payload) });
    if (andRestart) {
      await api('/api/control/restart', { method: 'POST' });
      toast('参数已保存并重启 radio-agent');
      setTimeout(refreshAll, 2000);
    } else {
      toast('参数已保存（重启后生效）');
      await loadStatus();
    }
  } catch (e) { toast('保存失败: ' + e.message); }
}

async function control(action) {
  try {
    await api('/api/control/' + action, { method: 'POST' });
    toast('已执行: ' + action);
    setTimeout(refreshAll, 1500);
  } catch (e) { toast('操作失败: ' + e.message); }
}

function connectSse() {
  const es = new EventSource('/api/events');
  es.addEventListener('update', () => { loadStatus().catch(()=>{}); loadRuns(true).then(loadTurns).catch(()=>{}); });
  es.onerror = () => { es.close(); setTimeout(connectSse, 3000); };
}

refreshAll().then(connectSse);
setInterval(() => loadStatus().catch(()=>{}), 8000);
</script>
</body>
</html>
"""


class DashboardHandler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def __init__(self, *args, env_file: Path, log_dir: Path, **kwargs):
        self.env_file = env_file
        self.log_dir = log_dir
        super().__init__(*args, **kwargs)

    def log_message(self, format, *args):
        return  # Keep console clean when running detached

    def _send_json(self, payload: dict, status: int = HTTPStatus.OK):
        body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, html: str):
        body = html.encode('utf-8')
        self.send_response(HTTPStatus.OK)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(body)

    def _send_audio(self, path: Path):
        size = path.stat().st_size
        range_header = self.headers.get('Range')
        start, end = 0, size - 1
        status = HTTPStatus.OK
        if range_header and range_header.startswith('bytes='):
            spec = range_header[6:].split(',')[0].strip()
            parts = spec.split('-', 1)
            try:
                if parts[0]:
                    start = int(parts[0])
                if len(parts) > 1 and parts[1]:
                    end = int(parts[1])
                if start < 0 or end >= size or start > end:
                    self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                    self.send_header('Content-Range', f'bytes */{size}')
                    self.send_header('Content-Length', '0')
                    self.end_headers()
                    return
                status = HTTPStatus.PARTIAL_CONTENT
            except ValueError:
                start, end = 0, size - 1
        length = end - start + 1
        self.send_response(status)
        self.send_header('Content-Type', 'audio/wav')
        self.send_header('Accept-Ranges', 'bytes')
        if status == HTTPStatus.PARTIAL_CONTENT:
            self.send_header('Content-Range', f'bytes {start}-{end}/{size}')
        self.send_header('Content-Length', str(length))
        self.end_headers()
        with path.open('rb') as fh:
            fh.seek(start)
            remaining = length
            while remaining > 0:
                chunk = fh.read(min(65536, remaining))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)

    def _handle_sse(self):
        self.send_response(HTTPStatus.OK)
        self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
        self.send_header('Cache-Control', 'no-cache')
        self.send_header('Connection', 'keep-alive')
        self.end_headers()
        current_run = ''
        offset = 0
        last_ping = time.monotonic()
        try:
            while True:
                runs = list_runs(self.log_dir)
                latest = runs[0]['run_id'] if runs else ''
                if latest != current_run:
                    current_run = latest
                    ev_path = (self.log_dir / current_run / 'events.jsonl') if current_run else None
                    offset = ev_path.stat().st_size if (ev_path and ev_path.exists()) else 0
                    self.wfile.write(b'event: update\ndata: {"reason":"run_changed"}\n\n')
                    self.wfile.flush()
                elif current_run:
                    ev_path = self.log_dir / current_run / 'events.jsonl'
                    if ev_path.exists():
                        size = ev_path.stat().st_size
                        if size > offset:
                            offset = size
                            self.wfile.write(b'event: update\ndata: {"reason":"events"}\n\n')
                            self.wfile.flush()
                if time.monotonic() - last_ping >= 15:
                    self.wfile.write(b': keepalive\n\n')
                    self.wfile.flush()
                    last_ping = time.monotonic()
                time.sleep(0.5)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            return

    def do_GET(self):
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path == '/' or path == '/index.html':
            return self._send_html(DASHBOARD_HTML)

        if path == '/api/status':
            pids = find_radio_pids()
            live = read_live_state(self.log_dir)
            try:
                tx = read_tx_settings(self.env_file)
            except Exception:
                tx = {}
            try:
                persona = read_persona_settings(self.env_file)
            except Exception:
                persona = {}
            return self._send_json({
                'ok': True,
                'running': bool(pids),
                'pids': pids,
                'tx_settings': tx,
                'persona': persona,
                **live,
            })

        if path == '/api/runs':
            return self._send_json({'ok': True, 'runs': list_runs(self.log_dir)})

        if path == '/api/events':
            return self._handle_sse()

        m_turns = re.fullmatch(r'/api/runs/([^/]+)/turns', path)
        if m_turns:
            run_id = urllib.parse.unquote(m_turns.group(1))
            hide_empty = qs.get('hide_empty', ['0'])[0] in ('1', 'true', 'yes')
            query = qs.get('q', [''])[0]
            turns = list_turns(self.log_dir, run_id, hide_empty=hide_empty, query=query)
            if turns is None:
                return self._send_json({'ok': False, 'error': 'Run not found'}, HTTPStatus.NOT_FOUND)
            return self._send_json({'ok': True, 'run_id': run_id, 'turns': turns})

        m_audio = re.fullmatch(r'/api/runs/([^/]+)/turns/([^/]+)/audio/([^/]+)', path)
        if m_audio:
            run_id = urllib.parse.unquote(m_audio.group(1))
            turn_id = urllib.parse.unquote(m_audio.group(2))
            filename = urllib.parse.unquote(m_audio.group(3))
            audio_path = resolve_audio_path(self.log_dir, run_id, turn_id, filename)
            if audio_path is None:
                return self._send_json({'ok': False, 'error': 'Audio not found'}, HTTPStatus.NOT_FOUND)
            return self._send_audio(audio_path)

        return self._send_json({'ok': False, 'error': 'Not found'}, HTTPStatus.NOT_FOUND)

    def do_POST(self):
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path

        if path == '/api/settings/tx':
            try:
                length = int(self.headers.get('Content-Length', '0'))
                raw = self.rfile.read(length) if length > 0 else b'{}'
                payload = json.loads(raw.decode('utf-8'))
                updated = update_tx_settings(self.env_file, payload)
                return self._send_json({'ok': True, 'tx_settings': updated})
            except Exception as exc:
                return self._send_json({'ok': False, 'error': str(exc)}, HTTPStatus.BAD_REQUEST)

        if path == '/api/settings/persona':
            try:
                length = int(self.headers.get('Content-Length', '0'))
                raw = self.rfile.read(length) if length > 0 else b'{}'
                payload = json.loads(raw.decode('utf-8'))
                updated = update_persona_settings(self.env_file, payload)
                return self._send_json({'ok': True, 'persona': updated})
            except Exception as exc:
                return self._send_json({'ok': False, 'error': str(exc)}, HTTPStatus.BAD_REQUEST)

        m_ctrl = re.fullmatch(r'/api/control/(start|stop|restart)', path)
        if m_ctrl:
            action = m_ctrl.group(1)
            try:
                if action == 'stop':
                    stopped = stop_radio()
                    return self._send_json({'ok': True, 'action': action, 'stopped': stopped})
                if action == 'start':
                    existing = find_radio_pids()
                    if existing:
                        return self._send_json({'ok': True, 'action': action, 'pids': existing, 'already_running': True})
                    pid = start_radio(self.env_file)
                    return self._send_json({'ok': True, 'action': action, 'pid': pid})
                if action == 'restart':
                    stopped = stop_radio()
                    time.sleep(0.8)
                    pid = start_radio(self.env_file)
                    return self._send_json({'ok': True, 'action': action, 'stopped': stopped, 'pid': pid})
            except Exception as exc:
                return self._send_json({'ok': False, 'error': str(exc)}, HTTPStatus.INTERNAL_SERVER_ERROR)

        return self._send_json({'ok': False, 'error': 'Not found'}, HTTPStatus.NOT_FOUND)


def create_server(env_file: Path, log_dir: Path, host: str = '0.0.0.0', port: int = 8765) -> ThreadingHTTPServer:
    handler = partial(DashboardHandler, env_file=env_file, log_dir=log_dir)
    return ThreadingHTTPServer((host, port), handler)


def serve_dashboard(env_file: Path, log_dir: Path, host: str = '0.0.0.0', port: int = 8765) -> int:
    server = create_server(env_file, log_dir, host=host, port=port)
    print(json.dumps({'event': 'web_started', 'host': host, 'port': port, 'log_dir': str(log_dir)}, ensure_ascii=False), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0
