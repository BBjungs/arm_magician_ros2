'use strict';
const el = id => document.getElementById(id);
const svgNS = 'http://www.w3.org/2000/svg';
let latest = null;
let displayed = null;
let selected = null;
let selectionLost = false;
let received = null;
let previewDeadline = 0;
let statusFailure = '';
let previewFailure = '';
let generation = 0;
let pending = false;
let reviewToken = '';
let measurementsRevision = 0;
const attestations = ['workspace_verified', 'mount_verified', 'stop_verified', 'observation_verified', 'interlock_verified'];

const format = (value, unit) => Array.isArray(value)
  ? value.map(v => v.toFixed(2)).join(' / ') + ' ' + unit : '—';

function startBlocker() {
  if (pending) return 'กำลังรอผลคำสั่ง';
  if (statusFailure) return statusFailure;
  if (received === null || performance.now() - received >= 1000) return 'กำลังรอสถานะล่าสุดจาก API';
  if (latest.mode !== 'HARDWARE') return 'Auto Center ต้องใช้แขนจริงและนาฬิกาฮาร์ดแวร์';
  if (latest.active) return 'Auto Center กำลังทำงาน';
  if (latest.blocker) return latest.blocker;
  if (!latest.station?.checks?.AUTO_CENTER_READY) return 'สถานียังไม่พร้อมสำหรับ Auto Center';
  if (latest.motion_authorization === 'unconfigured') return 'ตั้งไฟล์ Maintenance token บน Jetson แล้วรีสตาร์ตบริการ';
  if (latest.motion_authorization !== 'authorized') return 'กรอก Maintenance token ของสถานี';
  if (previewFailure) return previewFailure;
  if (!displayed || performance.now() >= previewDeadline) return 'กำลังรอภาพ RGB สด';
  if (!displayed.candidates.length) return 'ไม่พบชิ้นงานในภาพ RGB สด';
  if (selectionLost || (displayed.candidates.length > 1 && !selected)) {
    return 'เลือกชิ้นงานที่ต้องการในภาพ';
  }
  return '';
}

function buttons() {
  el('system').disabled = pending || !!latest?.active;
  const authorized = latest?.motion_authorization === 'authorized';
  const available = !pending && !latest?.active && authorized;
  el('plan').disabled = !available;
  el('home').disabled = !available || !latest?.station?.checks?.HARDWARE_READY;
  el('saveProfile').disabled = !available || !reviewToken
    || !attestations.every(name => el('commission').elements[name].closest('label').hidden
      || el('commission').elements[name].checked);
  el('invalidate').disabled = !available || latest?.station?.profile_status !== 'VERIFIED';
  const blocker = startBlocker();
  el('start').disabled = !!blocker;
  const hint = blocker === latest?.blocker ? latest.station?.blocker_hint : '';
  const detail = [latest?.message, blocker].filter(Boolean);
  const reason = [...new Set(detail)].join(' · ') || 'พร้อมรับคำสั่ง';
  if (el('reason').textContent !== reason) el('reason').textContent = reason;
  el('nextStep').textContent = hint || '';
  el('nextStep').hidden = !hint;
}

function requestHeaders() {
  return el('token').value ? {Authorization: 'Bearer ' + el('token').value} : {};
}

function showCheck(id, ready, label, waiting) {
  el(id).textContent = ready ? label : waiting;
  el(id).dataset.ready = !!ready;
}

function sameTarget(previous, candidate, gate) {
  if (previous.class_name !== candidate.class_name) return false;
  const [x, y, right, bottom] = previous.bbox;
  const [nx, ny, nright, nbottom] = candidate.bbox;
  const area = (right - x) * (bottom - y);
  const ratio = (nright - nx) * (nbottom - ny) / area;
  const overlap = Math.max(0, Math.min(right, nright) - Math.max(x, nx))
    * Math.max(0, Math.min(bottom, nbottom) - Math.max(y, ny));
  const distance = Math.hypot(...candidate.center.map((value, i) => value - previous.center[i]));
  return distance <= gate && ratio >= 0.5 && ratio <= 2 && overlap >= 0.2 * area;
}

function setRect(rect, box) {
  const [x, y, right, bottom] = box;
  for (const [name, value] of Object.entries({x, y, width: right - x, height: bottom - y})) {
    rect.setAttribute(name, value);
  }
}

function choose(index) {
  selected = displayed?.candidates[index] || null;
  selectionLost = false;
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
  const useLocked = s.active || (s.servo_state === 'CENTERED' && !selected
    && s.rgb_stamp === s.verified_rgb_stamp);
  const bbox = useLocked ? s.bbox : selected?.bbox;
  const target = useLocked ? s.target_center : selected?.center;
  el('box').toggleAttribute('hidden', !bbox);
  el('target').toggleAttribute('hidden', !target);
  if (bbox) setRect(el('box'), bbox);
  if (target) {
    el('target').setAttribute('cx', target[0]);
    el('target').setAttribute('cy', target[1]);
  }
  const error = s.servo_state === 'CENTERED' && !selected ? s.verified_pixel_error
    : useLocked ? s.pixel_error : target?.map((v, i) => v - s.image_size[i] / 2);
  el('error').textContent = format(error, 'px');
  buttons();
}

function render(s, requestedAt) {
  const station = s.station;
  const checks = station?.checks || {};
  const fault = station?.state === 'FAULT' || ['FAULT', 'MOTION_TIMEOUT', 'CAMERA_TIMEOUT',
    'ROBOT_ALARM', 'WORKSPACE_LIMIT', 'TARGET_LOST'].includes(s.servo_state);
  const state = s.active && !fault ? 'AUTO CENTERING' : fault ? 'FAULT' : s.servo_state;
  if (el('state').textContent !== state) el('state').textContent = state;
  el('mode').textContent = s.mode === 'SIMULATION' ? 'SIMULATION · ปิดการสั่ง Auto Center'
    : station?.auto_center_only && !checks.STATION_READY ? 'HARDWARE INSPECTION · ล็อก Real Motion' : 'HARDWARE';
  el('observeHome').hidden = !station?.auto_center_only;
  el('verifyInterlock').hidden = !station?.auto_center_only;
  el('authorizeMotion').hidden = !station?.auto_center_only || !checks.AUTO_CENTER_READY;
  if (el('authorizeMotion').hidden) el('motionConfirmed').checked = false;
  showCheck('robot', s.hardware_connected, 'ROBOT CONNECTED', 'ROBOT DISCONNECTED');
  showCheck('cameraStatus', checks.CAMERA_READY, 'CAMERA READY', 'CAMERA CHECK');
  showCheck('motionStatus', checks.MOTION_READY, 'ROS MOTION INTERFACES READY', 'MOTION CHECK');
  showCheck('stationStatus', checks.STATION_READY, 'STATION READY', 'STATION CHECK');
  showCheck('lock', s.target_locked, 'TARGET LOCKED', 'TARGET WAITING');
  el('station').textContent = [station?.homed ? 'HOME verified' : 'HOME pending',
    s.active ? s.servo_state : ''].filter(Boolean).join(' · ');
  el('credentials').hidden = s.motion_authorization !== 'required' && !el('token').value;
  el('system').hidden = !station?.recheck_required;
  el('runId').hidden = !s.run_id;
  el('runId').textContent = s.run_id ? 'Run ID ' + s.run_id : '';
  const binding = station?.binding;
  const robot = binding?.robot || station?.detected_robot;
  const camera = binding?.camera || station?.detected_camera;
  const intrinsics = camera?.intrinsics || station?.camera_intrinsics;
  el('detectedRobot').textContent = robot ? [robot.serial, robot.firmware].join(' · ') : '—';
  el('detectedCamera').textContent = camera
    ? [camera.model, camera.serial, camera.resolution?.join(' × ')].filter(Boolean).join(' · ') : '—';
  el('intrinsics').textContent = intrinsics
    ? `${intrinsics.image_width} × ${intrinsics.image_height} · fx/fy ${format([intrinsics.fx, intrinsics.fy], 'px')}`
      + ` · cx/cy ${format([intrinsics.cx, intrinsics.cy], 'px')} · ${intrinsics.frame_id}` : '—';
  el('detectedPose').textContent = [
    format(s.tcp_pose, 'mm / deg'), format(station?.firmware_home, 'mm / deg')].join(' · HOME ');
  const interfaces = station?.interfaces || {};
  const ros = Object.entries({...interfaces.robot, ...(interfaces.ptp ? {[interfaces.ptp]: interfaces.ptp_detected} : {})});
  el('detectedInterfaces').textContent = ros.map(([name, found]) => `${name} ${found ? '✓' : 'รอ'}`).join(' · ') || '—';
  el('discoveryStatus').textContent = [...Object.values(station?.hardware_startup || {}),
    station?.discovery_error].filter(Boolean).join(' · ');
  el('profile').textContent = station
    ? [station.profile_status, station.verification_utc].filter(Boolean).join(' · ') : '—';
  el('tcp').textContent = format(s.tcp_pose, 'mm / deg');
  el('move').textContent = format(s.last_move_mm, 'mm');
  el('corrections').textContent = s.corrections ?? 0;
  el('stable').textContent = `${s.stable_frames ?? 0} / 5`;
  el('depth').textContent = Number.isFinite(s.depth_mm) ? `${s.depth_mm.toFixed(1)} mm` : '—';
  if (!s.preview_jpeg) {
    clearImage();
    return;
  }
  buttons();
  const deadline = requestedAt + s.preview_valid_for_ms;
  if (!Number.isFinite(deadline) || performance.now() >= deadline) {
    clearImage();
    return;
  }
  const url = 'data:image/jpeg;base64,' + s.preview_jpeg;
  const image = new Image();
  image.onload = () => {
    if (latest !== s) return;
    if (performance.now() >= deadline) {
      clearImage();
      return;
    }
    if (selected && !s.active) {
      const matches = s.candidates.filter(item => sameTarget(selected, item, s.track_gate_px));
      selected = matches.length === 1 ? matches[0] : null;
      selectionLost = !selected;
    }
    if (s.active) {
      selected = null;
      selectionLost = false;
    }
    previewDeadline = deadline;
    previewFailure = '';
    el('camera').src = url;
    el('camera').hidden = false;
    renderImage(s);
  };
  image.onerror = () => {
    if (latest !== s) return;
    previewFailure = 'เปิดภาพ RGB ล่าสุดไม่สำเร็จ';
    clearImage();
  };
  image.src = url;
}

function clearImage() {
  displayed = null;
  selectionLost ||= !!selected;
  selected = null;
  previewDeadline = 0;
  el('camera').hidden = true;
  el('candidates').replaceChildren();
  el('objects').replaceChildren(new Option('เลือกชิ้นงาน', ''));
  el('box').setAttribute('hidden', '');
  el('target').setAttribute('hidden', '');
  el('error').textContent = format(latest?.verified_pixel_error, 'px');
  buttons();
}

async function poll() {
  const requestedAt = performance.now();
  try {
    const response = await fetch('/api/visual_servo/center/status', {
      headers: requestHeaders(), cache: 'no-store', signal: AbortSignal.timeout(1000),
    });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const status = await response.json();
    if (!latest && status.station?.profile_status === 'MISSING') el('setup').open = true;
    latest = status;
    received = requestedAt;
    statusFailure = '';
    render(latest, requestedAt);
  } catch (error) {
    latest = null;
    received = null;
    el('state').textContent = 'DISCONNECTED';
    statusFailure = error.name === 'TimeoutError' ? 'API สถานะตอบกลับเกินเวลา' : 'อ่านสถานะจาก API ไม่ได้';
    statusFailure += ' หากยืนยันการหยุดไม่ได้ให้ใช้ E-STOP';
    el('tcp').textContent = '—';
    showCheck('robot', false, '', 'ROBOT UNKNOWN');
    showCheck('cameraStatus', false, '', 'CAMERA UNKNOWN');
    showCheck('motionStatus', false, '', 'MOTION UNKNOWN');
    showCheck('stationStatus', false, '', 'STATION UNKNOWN');
    showCheck('lock', false, '', 'TARGET UNKNOWN');
    clearImage();
  } finally {
    setTimeout(poll, 200);
  }
}

async function command(action, payload = {}) {
  const current = ++generation;
  const plannedRevision = measurementsRevision;
  pending = true;
  buttons();
  const headers = {'Content-Type': 'application/json', ...requestHeaders()};
  try {
    const timeout = action === 'station/commission' ? 90000 : action === 'station/observe_home' ? 25000 : 5000;
    const response = await fetch('/api/visual_servo/' + action, {
      method: 'POST', headers, body: JSON.stringify(payload),
      signal: AbortSignal.timeout(timeout),
    });
    const body = await response.text();
    if (!response.ok) {
      let detail;
      try { detail = JSON.parse(body).detail; } catch (_) { detail = body; }
      throw new Error(detail || `HTTP ${response.status}`);
    }
    if (current === generation) {
      const result = JSON.parse(body);
      el('command').textContent = result.homed && action === 'station/observe_home' ? 'ตรวจยืนยัน HOME แล้ว' : result.blocker || (action === 'stop' ? 'ส่ง STOP แล้ว รอยืนยันสถานะ' : 'รับคำสั่งแล้ว');
      if (result.review_token && plannedRevision === measurementsRevision) {
        reviewToken = result.review_token;
        el('planResult').textContent = 'ตรวจเส้นทางแล้ว · TCP ' + format(result.poses[0], 'mm / deg')
          + ' · ตรวจรับพื้นที่และการหยุดจริงก่อนบันทึก';
      }
      if (result.saved || result.invalidated) {
        reviewToken = '';
        el('planResult').textContent = result.saved ? 'บันทึก Station Profile แล้ว' : 'ยกเลิก Station Profile แล้ว';
      }
    }
  } catch (error) {
    if (current === generation) {
      el('command').textContent = error.name === 'TimeoutError'
        ? 'หมดเวลารอผลคำสั่ง ตรวจสถานะก่อนสั่งซ้ำ หากยืนยันการหยุดไม่ได้ให้ใช้ E-STOP' : error.message;
      if (action === 'station/commission' && payload.save) reviewToken = '';
    }
  } finally {
    if (current === generation) {
      pending = false;
      received = null;
      buttons();
    }
  }
}

el('objects').addEventListener('change', () => choose(el('objects').value));
el('token').addEventListener('input', () => {
  received = null;
  buttons();
});
el('system').addEventListener('click', () => command('station/check'));
el('home').addEventListener('click', () => command('station/observe_home', {operator_home: true}));
el('motionConfirmed').addEventListener('change', buttons);
el('start').addEventListener('click', () => {
  if (el('start').disabled) return;
  const confirmed = el('motionConfirmed').checked;
  el('motionConfirmed').checked = false;
  command('center', {
    point: selected?.center, rgb_stamp: displayed?.rgb_stamp, motion_authorized: true,
    workspace_clear: confirmed, estop_ready: confirmed, interlock_ready: confirmed,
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
  const save = event.submitter.value === 'save';
  if (!save) reviewToken = '';
  command('station/commission', {...fields, save, review_token: reviewToken});
});
el('commission').addEventListener('input', event => {
  if (!attestations.includes(event.target.name)) {
    measurementsRevision += 1;
    reviewToken = '';
    el('planResult').textContent = 'ตรวจ TCP และเส้นทาง Probe สำหรับค่าที่กรอกล่าสุด';
  }
  buttons();
});
el('invalidate').addEventListener('click', () => command('station/invalidate'));
setInterval(buttons, 250);
poll();
