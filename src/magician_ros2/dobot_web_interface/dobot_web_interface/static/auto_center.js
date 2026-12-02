'use strict';
const el = id => document.getElementById(id);
const svgNS = 'http://www.w3.org/2000/svg';
let latest = null;
let displayed = null;
let selected = null;
let received = 0;
let generation = 0;
let pending = false;

const format = (value, unit) => Array.isArray(value)
  ? value.map(v => v.toFixed(2)).join(' / ') + ' ' + unit : '—';

function buttons() {
  el('system').disabled = pending || !!latest?.active;
  el('start').disabled = pending || Date.now() - received >= 1000 || !!latest?.active
    || !latest?.station?.checks?.AUTO_CENTER_READY || !!latest.blocker || latest.mode !== 'HARDWARE'
    || (displayed?.candidates.length > 1 && !selected);
}

function setRect(rect, box) {
  const [x, y, right, bottom] = box;
  for (const [name, value] of Object.entries({x, y, width: right - x, height: bottom - y})) {
    rect.setAttribute(name, value);
  }
}

function choose(index) {
  selected = displayed?.candidates[index] || null;
  renderImage(displayed);
}

function renderImage(s) {
  if (!s) return;
  displayed = s;
  const [w, h] = s.image_size;
  el('overlay').setAttribute('viewBox', `0 0 ${w} ${h}`);
  el('reference').setAttribute('d', `M${w / 2 - 12} ${h / 2}h24 M${w / 2} ${h / 2 - 12}v24`);
  el('candidates').replaceChildren();
  el('objects').replaceChildren(new Option('เลือกชิ้นงาน', ''));
  s.candidates.forEach((item, index) => {
    const rect = document.createElementNS(svgNS, 'rect');
    setRect(rect, item.bbox);
    rect.setAttribute('fill', 'transparent');
    rect.setAttribute('stroke', '#fbbf24');
    rect.style.pointerEvents = 'all';
    rect.style.cursor = 'pointer';
    rect.addEventListener('click', () => choose(index));
    el('candidates').append(rect);
    el('objects').add(new Option(`${index + 1} · ${item.center.map(Math.round).join(', ')} px`, String(index)));
  });
  el('objects').value = selected ? String(s.candidates.indexOf(selected)) : '';
  const useLocked = s.active || (s.servo_state === 'CENTERED' && !selected);
  const bbox = useLocked ? s.bbox : selected?.bbox;
  const target = useLocked ? s.target_center : selected?.center;
  el('box').toggleAttribute('hidden', !bbox);
  el('target').toggleAttribute('hidden', !target);
  if (bbox) setRect(el('box'), bbox);
  if (target) {
    el('target').setAttribute('cx', target[0]);
    el('target').setAttribute('cy', target[1]);
  }
  const error = useLocked ? s.pixel_error : target?.map((v, i) => v - s.image_size[i] / 2);
  el('error').textContent = format(error, 'px');
  buttons();
}

function render(s) {
  el('state').textContent = s.servo_state;
  el('mode').textContent = s.mode === 'SIMULATION' ? 'SIMULATION · ปิดการสั่ง Auto Center' : 'HARDWARE';
  el('reason').textContent = [s.message, s.blocker].filter(Boolean).join(' · ') || 'พร้อมรับคำสั่ง';
  el('station').textContent = s.station
    ? [s.station.state, s.station.homed ? 'HOME verified' : 'HOME pending',
       ...Object.keys(s.station.checks).filter(key => s.station.checks[key] && key !== s.station.state)].join(' · ')
    : 'รอข้อมูลสถานี';
  el('tcp').textContent = format(s.tcp_pose, 'mm / deg');
  el('move').textContent = format(s.last_move_mm, 'mm');
  el('corrections').textContent = s.corrections ?? 0;
  el('robot').textContent = `${s.hardware_connected ? 'Connected' : 'Disconnected'} / ${s.control.state} · ${s.motion_ready ? 'PTP Ready' : 'PTP Unavailable'}`;
  el('lock').textContent = s.target_locked ? 'LOCKED' : '—';
  el('stable').textContent = `${s.stable_frames ?? 0} / 5`;
  el('depth').textContent = Number.isFinite(s.depth_mm) ? `${s.depth_mm.toFixed(1)} mm` : '—';
  if (!s.preview_jpeg) {
    clearImage();
    return;
  }
  const url = 'data:image/jpeg;base64,' + s.preview_jpeg;
  const image = new Image();
  image.onload = () => {
    if (latest !== s) return;
    if (selected && !s.active) {
      const matches = s.candidates.filter(item => item.bbox.every(
        (coordinate, index) => Math.abs(coordinate - selected.bbox[index]) <= 4));
      selected = matches.length === 1 ? matches[0] : null;
    }
    if (s.active) selected = null;
    el('camera').src = url;
    el('camera').hidden = false;
    renderImage(s);
  };
  image.src = url;
}

function clearImage() {
  displayed = null;
  selected = null;
  el('camera').hidden = true;
  el('candidates').replaceChildren();
  el('objects').replaceChildren(new Option('เลือกชิ้นงาน', ''));
  el('box').setAttribute('hidden', '');
  el('target').setAttribute('hidden', '');
  el('error').textContent = '—';
  buttons();
}

async function poll() {
  try {
    const response = await fetch('/api/visual_servo/center/status', {cache: 'no-store', signal: AbortSignal.timeout(1000)});
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    latest = await response.json();
    received = Date.now();
    render(latest);
  } catch (_) {
    latest = null;
    received = 0;
    el('state').textContent = 'DISCONNECTED';
    el('reason').textContent = 'ขาดการเชื่อมต่อ หากยืนยันการหยุดไม่ได้ให้ใช้ E-STOP';
    el('tcp').textContent = '—';
    el('robot').textContent = 'Disconnected';
    el('lock').textContent = '—';
    clearImage();
  } finally {
    setTimeout(poll, 200);
  }
}

async function command(action, payload = {}) {
  const current = ++generation;
  pending = true;
  buttons();
  const headers = {'Content-Type': 'application/json'};
  if (el('token').value) headers.Authorization = 'Bearer ' + el('token').value;
  try {
    const response = await fetch('/api/visual_servo/' + action, {
      method: 'POST', headers, body: JSON.stringify(payload), signal: AbortSignal.timeout(5000),
    });
    const body = await response.text();
    if (!response.ok) {
      let detail;
      try { detail = JSON.parse(body).detail; } catch (_) { detail = body; }
      throw new Error(detail || `HTTP ${response.status}`);
    }
    if (current === generation) {
      const result = JSON.parse(body);
      el('command').textContent = result.blocker || (action === 'stop' ? 'ส่ง STOP แล้ว รอยืนยันสถานะ' : 'รับคำสั่งแล้ว');
      if (action.startsWith('station/')) el('stationDetail').textContent = JSON.stringify(result, null, 2);
    }
  } catch (error) {
    if (current === generation) el('command').textContent = error.message;
  } finally {
    if (current === generation) {
      pending = false;
      received = 0;
      buttons();
    }
  }
}

el('objects').addEventListener('change', () => choose(el('objects').value));
el('system').addEventListener('click', () => command('station/check'));
el('start').addEventListener('click', () => {
  if (!el('start').disabled) command('center', {
    point: selected?.center, rgb_stamp: displayed?.rgb_stamp, motion_authorized: true,
  });
});
el('stop').addEventListener('click', () => command('stop'));
const measurements = {
  assembly_radius_mm: 'รัศมีชุดกล้องและหัวดูด (mm)', clearance_mm: 'ระยะเผื่อ (mm)',
  stop_depth_mm: 'ระยะ depth ต่ำสุด (mm)', center_stop_margin_mm: 'ระยะหยุดที่วัดได้รวมระยะเผื่อ (mm)',
  center_stop_settle_sec: 'เวลาหยุดที่วัดได้รวมระยะเผื่อ (s)', velocity_ratio: 'อัตราความเร็ว',
  acceleration_ratio: 'อัตราความเร่ง', initial_probe_mm: 'ระยะ probe (mm)',
  max_step_mm: 'ระยะต่อคำสั่ง (mm)', max_travel_mm: 'ระยะสะสมสูงสุด (mm)',
  max_iterations: 'จำนวนคำสั่งสูงสุด',
};
for (const [name, title] of Object.entries(measurements)) {
  const label = document.createElement('label');
  label.append(title);
  const input = document.createElement('input');
  Object.assign(input, {name, type: 'number', step: 'any', required: true});
  label.append(input);
  el('measurements').append(label);
}
el('commission').addEventListener('submit', event => {
  event.preventDefault();
  const fields = {};
  for (const input of el('commission').querySelectorAll('input')) {
    if (input.type === 'checkbox') fields[input.name] = input.checked;
    else if (input.type === 'number') fields[input.name] = input.valueAsNumber;
    else if (input.name.startsWith('free_volume')) fields[input.name] = input.value.trim().split(/[\s,]+/).map(Number);
    else fields[input.name] = input.value;
  }
  command('station/commission', {...fields, save: event.submitter.value === 'save'});
});
el('invalidate').addEventListener('click', () => command('station/invalidate'));
setInterval(buttons, 250);
poll();
