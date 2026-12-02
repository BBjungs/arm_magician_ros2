"""ROS/web transport for adaptive IBVS; all physical actions stay behind guards."""

import os
import threading
import time
from collections import deque
from pathlib import Path

import numpy as np
from ament_index_python.packages import get_package_share_directory
from dobot_msgs.action import PointToPoint
from dobot_msgs.srv import EvaluatePTPTrajectory

from dobot_vision_yolo.auto_center import AutoCenter, CenterStop, MIN_STEP_MM, POSE_TOLERANCE
from dobot_vision_yolo.visual_servo_controller import (
    AdaptiveIBVS, Observation, SafeStop, ServoConfig, TargetTracker,
)
from dobot_web_interface.auto_station import fingerprint as fingerprint_profile


OWNER = 'visual_servo'


class VisualServoRuntime:
    def __init__(self, node, config_path=''):
        self.node = node
        path = config_path or str(Path(get_package_share_directory('dobot_vision_yolo'))
                                  / 'config' / 'visual_servo.yaml')
        self.config = ServoConfig.load(path)
        self.validator = node.create_client(
            EvaluatePTPTrajectory, 'dobot_visual_servo_validation_service')
        self.lock = threading.RLock()
        self.worker = None
        self.enabled_until = 0.
        self.controller = AdaptiveIBVS(self.config, self)
        self.tracker = TargetTracker(self.config)
        self.pause_requested = False
        self.uncertain_motion = False
        self.last_packet = None
        self.stop_reason = ''
        self.stop_generation = 0
        self.validated_at = float('-inf')
        self.centering = False
        self.center_packet = {}
        self.center_received = None
        self.center_frames = deque(maxlen=16)
        self.stamped_xyz = None
        self.joint_stamp = None
        self.station = None
        self.setup_motion = ''
        self.station_lease = None

    def stamped_tcp(self, msg):
        p = msg.pose.position
        stamp = msg.header.stamp.sec + msg.header.stamp.nanosec / 1e9
        with self.node._goal_lock:
            self.stamped_xyz = (np.array([p.x, p.y, p.z]) * 1000., stamp, msg.header.frame_id)

    def stamped_joints(self, msg):
        required = [f'magician_joint_{index}' for index in range(1, 5)]
        if (len(msg.name) != len(msg.position) or not set(required).issubset(msg.name)
                or not np.isfinite(msg.position).all()):
            return
        with self.node._goal_lock:
            self.joint_stamp = msg.header.stamp.sec + msg.header.stamp.nanosec / 1e9

    def _center_rgb(self, msg):
        packet = self.node._parse_json_message(msg.data, 'Auto Center RGB')
        with self.node._vision_lock:
            self.center_packet = packet
            self.center_received = time.monotonic()
            self.center_frames.append(packet)

    @property
    def active(self):
        return self.worker is not None and self.worker.is_alive()

    @property
    def rgb_only_commissioned(self):
        if self.station is not None and not self.active:
            try:
                return self.station.resolve_profile()[1].center_allow_rgb_only is True
            except (SafeStop, TypeError, ValueError, KeyError):
                return False
        c = self.config
        return c.center_commissioned is True and c.center_allow_rgb_only is True

    def ros_now(self):
        return self.node.get_clock().now().nanoseconds / 1e9

    def _workspace_contains(self, pose, *, centering):
        workspace = self.node._safety().config.workspace
        if not centering:
            return workspace.contains(pose)
        margin = self.config.center_stop_margin_mm
        xy_reserve = np.array([margin, margin, 0., 0.])
        return workspace.contains(pose - xy_reserve) and workspace.contains(pose + xy_reserve)

    def robot(self, allow_motion=False, centering=False, *, require_home=True,
              require_workspace=True, allow_startup=False):
        n, c, now = self.node, self.config, time.monotonic()
        with n._goal_lock:
            tcp = np.asarray(n._latest_tcp_pose, dtype=float)
            joints = np.asarray(n._latest_joints_deg, dtype=float)
            stamps = (n._latest_tcp_pose_time, n._latest_joints_time)
            pose_source = getattr(n, '_latest_tcp_pose_source', '')
            busy = n._active_goal_handle is not None
            homed = n._homing_confirmed
            stamped_xyz = self.stamped_xyz
            joint_stamp = self.joint_stamp
        with n._integration_lock:
            alarms, alarm_time, fault = n._alarm_codes, n._alarm_time, n._system_fault
            startup = n._startup_action_active
        if (tcp.shape != (4,) or joints.shape != (4,)
                or not np.isfinite(np.r_[tcp, joints]).all()
                or any(s is None or not 0 <= now - s <= c.feedback_timeout_sec
                       for s in (*stamps, alarm_time))):
            raise CenterStop('FAULT', 'Robot TCP/joint/alarm feedback is missing or stale')
        if alarms:
            raise CenterStop('ROBOT_ALARM', f'Dobot alarms {alarms}; resolve alarms and HOME')
        if alarms is None or (require_home and not homed) or fault:
            raise CenterStop('FAULT', fault or 'Confirm robot alarms are clear and HOME the robot')
        if (startup and not allow_startup) or n._calibration_is_active():
            raise SafeStop('Startup/calibration owns motion')
        if busy and not allow_motion:
            raise SafeStop('A robot motion is still pending')
        if centering:
            if n.get_parameter('use_sim_time').value:
                raise CenterStop('FAULT', 'Auto Center hardware requires the hardware clock')
            if pose_source != n.tcp_pose_topic:
                raise CenterStop('FAULT', 'Auto Center requires native /dobot_pose_raw telemetry')
            now_ros = self.ros_now()
            if joint_stamp is None or not 0 <= now_ros - joint_stamp <= c.feedback_timeout_sec:
                raise CenterStop('FAULT', 'Stamped /joint_states telemetry is missing or stale')
            if (stamped_xyz is None or stamped_xyz[2] != 'magician_base_link'
                    or not np.isfinite(stamped_xyz[0]).all()
                    or not 0 <= now_ros - stamped_xyz[1] <= c.feedback_timeout_sec):
                raise CenterStop('FAULT', 'Stamped /dobot_TCP telemetry is missing, stale or invalid')
            if not allow_motion and np.max(np.abs(tcp[:3] - stamped_xyz[0])) > .35:
                raise CenterStop('FAULT', 'Stamped /dobot_TCP disagrees with the raw TCP pose')
        if require_workspace:
            if not n._safety().config.allow_real_motion:
                raise SafeStop('Workspace safety config does not authorize real motion')
            if not self._workspace_contains(tcp, centering=centering):
                raise CenterStop('WORKSPACE_LIMIT', 'Current TCP is outside workspace')
            c.check_geometry(tcp, tcp, centering=centering)
        return tcp, stamps[0]

    def packet(self, *, centering=False, after_stamp=0.):
        n = self.node
        with n._vision_lock:
            packet = dict(n._vision_detections or {})
            received = n._vision_detections_time
            if centering:
                rgb, rgb_received = self.center_packet, self.center_received
        if centering:
            if rgb_received is None or time.monotonic() - rgb_received > self.config.target_timeout_sec:
                raise CenterStop('CAMERA_TIMEOUT', 'No fresh Auto Center RGB; check Orbbec and object fusion')
            if rgb.get('error') or not isinstance(rgb.get('detections'), list):
                raise CenterStop('CAMERA_TIMEOUT', 'Invalid Auto Center RGB packet')
            return self._with_depth(rgb, packet, after_stamp)
        if received is None or not 0 <= time.monotonic() - received <= self.config.target_timeout_sec:
            raise SafeStop('RGB-D detection stream timed out')
        return packet

    def _with_depth(self, rgb, depth, after_stamp):
        stamp = depth.get('depth_stamp', 0.)
        depth_rgb_stamp = depth.get('rgb_stamp', 0.)
        if (depth.get('registered_depth') is not True or depth.get('error')
                or rgb.get('rgb_frame_id') != depth.get('rgb_frame_id')
                or rgb.get('image_size') != depth.get('image_size')
                or stamp <= after_stamp or depth_rgb_stamp <= after_stamp
                or abs(rgb.get('rgb_stamp', 0.) - depth_rgb_stamp) > self.config.max_sync_delta_sec):
            return rgb
        detections = []
        for item in rgb.get('detections', []):
            uv = np.array(item['center_pixel'])
            matches = [candidate for candidate in depth.get('detections', [])
                       if candidate.get('class_name') == item.get('class_name')
                       and candidate.get('depth_valid') is True
                       and np.linalg.norm(uv - candidate['center_pixel']) <= 6.]
            detections.append(dict(item, depth_valid=len(matches) == 1,
                                   depth_mm=matches[0]['depth_mm'] if len(matches) == 1 else None))
        return dict(rgb, detections=detections, depth_stamp=stamp, registered_depth=True)

    def _center_target(self, tracker, packet, after_stamp=0., point=None, *, check_depth=True):
        try:
            value = tracker.select(packet, self.ros_now(), after_stamp, point)
        except SafeStop as exc:
            state = 'TARGET_LOST' if 'Target lost' in str(exc) else 'CAMERA_TIMEOUT'
            raise CenterStop(state, str(exc)) from exc
        depth = value[0][2]
        if check_depth and np.isfinite(depth) and depth <= self.config.stop_depth_mm:
            raise CenterStop('WORKSPACE_LIMIT', 'Measured depth is inside the non-contact boundary')
        if check_depth and not np.isfinite(depth) and not self.rgb_only_commissioned:
            raise CenterStop('CAMERA_TIMEOUT', 'Fresh registered target depth is unavailable; verify depth or commission RGB-only operation')
        return value

    def health(self, allow_motion=False, require_enable=True):
        n = self.node
        if require_enable:
            if time.monotonic() >= self.enabled_until:
                if self.centering and n._vision_cancel_event.is_set():
                    raise CenterStop(self.stop_state if self.stop_reason else 'STOPPED',
                                     self.stop_reason or 'STOP requested')
                raise SafeStop('Operator motion authorization expired')
            if n._vision_cancel_event.is_set() or n._operator_cancel_event.is_set():
                if self.centering:
                    raise CenterStop(self.stop_state if self.stop_reason else 'STOPPED',
                                     self.stop_reason or 'STOP requested')
                raise SafeStop(self.stop_reason or 'STOP/cancel requested')
            if n._control_snapshot()['owner'] != OWNER:
                raise SafeStop('Visual servo does not own robot control')
        if self.centering and self.station is not None:
            self._check_station_lease()
        tcp, stamp = self.robot(allow_motion=allow_motion, centering=self.centering,
                                require_home=self.setup_motion != 'HOME')
        packet = self.packet(centering=True) if self.centering else self.packet()
        if self.setup_motion:
            if not 0 <= self.ros_now() - packet.get('rgb_stamp', 0.) <= self.config.target_timeout_sec:
                raise CenterStop('CAMERA_TIMEOUT', 'Fresh RGB is required during station setup')
            return tcp, stamp
        # During a motion the same frame may be seen multiple times. Its source
        # age still has to be fresh, and target association must remain unique.
        probe = self.tracker.fork()
        if self.centering:
            anchor = self.controller.anchor
            if anchor is not None and np.max(np.abs(tcp[2:] - anchor[2:])) > POSE_TOLERANCE:
                raise CenterStop('FAULT', 'Measured Z/R drifted from the observation pose')
            self._center_target(probe, packet)
        else:
            probe.select(packet, self.ros_now())
        return tcp, stamp

    def enable(self, payload):
        with self.lock:
            generation = self.stop_generation
            if self.station is not None or self.config.center_commissioned:
                raise SafeStop('This station profile authorizes XY Auto Center only')
            if self.active:
                raise RuntimeError('Approach is already active')
            if any(payload.get(key) is not True for key in
                   ('workspace_clear', 'estop_tested', 'assembly_envelope_confirmed')):
                raise ValueError('Confirm clear workspace, tested E-STOP and measured assembly envelope')
            if self.node._operation_is_active():
                raise RuntimeError('Another operation owns the robot')
            self.tracker = TargetTracker(self.config)
            if self.centering:
                self.robot()
                self.tracker.select(self.packet(), self.ros_now())
            else:
                self.health(require_enable=False)
            if not self.validator.service_is_ready() or not self.node.ptp_action.server_is_ready():
                raise RuntimeError('Strict trajectory validator or PTP action is unavailable')
            with self.node._control_lock:
                if generation != self.stop_generation:
                    raise SafeStop('STOP arrived during ENABLE')
                control = self.node._control_snapshot()
                if control['state'] != 'IDLE' or control['owner']:
                    raise SafeStop('Robot control is busy or faulted')
                self.enabled_until = time.monotonic() + self.config.enable_timeout_sec
                self.centering = False
                self.controller = AdaptiveIBVS(self.config, self)
                self.controller.transition('ENABLED')
            return {'accepted': True, 'motion_command_sent': False}

    def start(self):
        with self.lock:
            if self.centering or self.active or time.monotonic() >= self.enabled_until:
                raise RuntimeError('Explicit ENABLE is required before START APPROACH')
            self.health(require_enable=False)
            with self.node._control_lock:
                if time.monotonic() >= self.enabled_until:
                    raise SafeStop('STOP or enable expiry arrived during START')
                ticket = self.node._begin_control_operation(OWNER)
            self.controller = AdaptiveIBVS(self.config, self)
            self.tracker = TargetTracker(self.config)
            self.pause_requested = False
            self.uncertain_motion = False
            self.stop_reason = ''
            self.worker = threading.Thread(target=self._run, args=(ticket,), daemon=True)
            self.worker.start()
            return {'accepted': True}

    def _center_ready(self, *, at_observation):
        c, n = self.config, self.node
        if (c.center_commissioned is not True or not isinstance(c.center_evidence, str)
                or not c.center_evidence.strip()
                or not 0 < c.center_stop_settle_sec < c.enable_timeout_sec
                or c.center_stop_margin_mm <= 0):
            raise CenterStop('WORKSPACE_LIMIT', 'Commission the station envelope and measure stop distance/time')
        if os.environ.get('MAGICIAN_TOOL') != 'suction_cup':
            raise CenterStop('WORKSPACE_LIMIT', 'Launch with the commissioned suction_cup model')
        if c.initial_probe_mm < MIN_STEP_MM:
            raise CenterStop('FAULT', 'Configure a probe of at least 0.3 mm to exceed PTP arrival tolerance')
        tcp, _ = self.robot(allow_motion=not at_observation, centering=True)
        pose = np.asarray(c.center_observation_pose_mm, dtype=float)
        if (pose.shape != (4,) or not np.isfinite(pose).all()
                or not self._workspace_contains(pose, centering=True)):
            raise CenterStop('WORKSPACE_LIMIT', 'Configure a surveyed observation TCP pose')
        c.check_geometry(pose, pose, centering=True)
        if at_observation and np.max(np.abs(tcp - pose)) > POSE_TOLERANCE:
            raise CenterStop('WORKSPACE_LIMIT', f'Move to the commissioned observation pose {pose.tolist()}')
        if not self.validator.service_is_ready() or not n.ptp_action.server_is_ready():
            raise CenterStop('FAULT', 'Check the strict trajectory validator and /PTP_action server')

    def start_center(self, payload):
        if not isinstance(payload, dict):
            raise ValueError('Expected an Auto Center selection and station confirmations')
        generation = self.stop_generation
        admission = self.node._motion_admission_lock
        if not admission.acquire(blocking=False):
            raise RuntimeError('Wait for the pending manual motion or HOME request')
        try:
            return self._start_center(payload, generation)
        finally:
            admission.release()

    def _start_center(self, payload, generation):
        with self.lock:
            n = self.node
            if self.active or n._operation_is_active():
                raise RuntimeError('Another operation owns the robot')
            if self.station is None and any(payload.get(key) is not True for key in
                   ('workspace_clear', 'estop_tested', 'assembly_envelope_confirmed')):
                raise ValueError('Confirm clear workspace, tested E-STOP and measured assembly envelope')
            if self.station is not None:
                if payload.get('motion_authorized') is not True:
                    raise ValueError('Authorize motion with the workcell clear and physical E-STOP available')
                if not self.station.started or self.station.session_fault:
                    raise SafeStop(self.station.session_fault or 'Press START SYSTEM to review the station')
                profile, config, poses = self.station.resolve_profile()
                if (not n.ptp_action.server_is_ready() or not self.validator.service_is_ready()
                        or not self.station.observation_validator.service_is_ready()):
                    raise SafeStop('PTP or a trajectory validation service is offline')
                tcp, _ = self.robot(centering=True, require_home=False, require_workspace=False)
                config.check_geometry(tcp, tcp, centering=True)
                if not self.node._homing_confirmed:
                    reference = profile.get('reference_pose')
                    if (os.environ.get('DOBOT_GUARDED_HOME') != '1' or reference is None
                            or np.max(np.abs(tcp - reference)) > POSE_TOLERANCE):
                        raise SafeStop('Automatic HOME requires the verified firmware HOME start pose; use the station HOME procedure')
                self._start_worker(generation, TargetTracker(config, centering=True), config,
                                   (profile, poses, fingerprint_profile(profile)), payload)
                return {'accepted': True}
            point = np.asarray(payload.get('point'), dtype=float)
            if point.shape != (2,) or not np.isfinite(point).all():
                raise ValueError('Select the object in the live RGB image')
            self._center_ready(at_observation=True)
            with n._vision_lock:
                selected = next((frame for frame in reversed(self.center_frames)
                                 if frame.get('rgb_stamp') == payload.get('rgb_stamp')), None)
            if selected is None:
                raise ValueError('Select the target again on the latest RGB image')
            tracker = TargetTracker(self.config, centering=True)
            self._center_target(tracker, selected, point=point, check_depth=False)
            live = self.packet(centering=True)
            self._center_target(tracker.fork(), live)
            self._start_worker(generation, tracker, self.config)
            return {'accepted': True}

    def _start_worker(self, generation, tracker, config, lease=None, selection=None):
        n = self.node
        with n._control_lock:
            if generation != self.stop_generation:
                raise CenterStop('STOPPED', 'STOP arrived during Auto Center admission')
            ticket = n._begin_control_operation(OWNER)
            self.config = config
            self.station_lease = lease
            self.setup_motion = 'CHECK_STATION' if lease else ''
            self.centering = True
            self.enabled_until = time.monotonic() + config.enable_timeout_sec
            self.controller = AutoCenter(config, self)
            self.controller.transition('CHECK_HARDWARE')
            self.tracker = tracker
            self.pause_requested = False
            self.uncertain_motion = False
            self.stop_reason = ''
        self.worker = threading.Thread(target=self._run, args=(ticket, selection), daemon=True)
        self.worker.start()

    def _check_station_lease(self):
        if self.station.session_fault:
            raise CenterStop('FAULT', self.station.session_fault)
        profile, _, _ = self.station.resolve_profile()
        if self.station_lease is None or fingerprint_profile(profile) != self.station_lease[2]:
            raise CenterStop('COMMISSIONING_REQUIRED', 'Station profile changed during Auto Center')

    def _setup_station(self, selection):
        profile, poses, _ = self.station_lease
        self.controller.transition('CHECK_STATION')
        if not self.node._homing_confirmed:
            self.setup_motion = 'HOME'
            self.controller.transition('HOME')
            self.wait_settled()
            position = np.asarray(profile['reference_pose'])
            self._validate_setup_move(position, homing=True)
            self.move(position, self.config.velocity_ratio, self.config.acceleration_ratio)
            with self.node._goal_lock:
                self.node._homing_confirmed = True
        self.setup_motion = 'AUTO_OBSERVATION'
        self.controller.transition('AUTO_OBSERVATION')
        settled = self.wait_settled()
        packet = self._fresh_setup_frame(settled)
        tcp, _ = self.health()
        target = self._choose_observation(tcp, poses, packet)
        if target is not None:
            self._validate_setup_move(target)
            settled = self.move(target, self.config.velocity_ratio, self.config.acceleration_ratio)
            achieved, _ = self.health()
            self.controller.travel += float(np.linalg.norm(achieved[:2] - tcp[:2]))
            packet = self._fresh_setup_frame(settled)
            # A preview selection cannot establish identity after a view change.
            selection = None
        point = None
        if selection and selection.get('point') is not None:
            point = np.asarray(selection['point'], dtype=float)
            if point.shape != (2,) or not np.isfinite(point).all():
                raise SafeStop('Select a detected object in the current RGB view')
            with self.node._vision_lock:
                old = next((item for item in reversed(self.center_frames)
                            if item.get('rgb_stamp') == selection.get('rgb_stamp')), None)
            if old is None:
                raise SafeStop('Target selection expired; select from the latest preview')
            self._center_target(self.tracker, old, point=point, check_depth=False)
        self._center_target(self.tracker, packet)
        self.center_settled_at = settled
        self.setup_motion = ''

    def target_candidates(self, packet, config=None):
        candidates = []
        for item in packet.get('detections', []):
            try:
                tracker = TargetTracker(config or self.config, centering=True)
                self._center_target(tracker, dict(packet, detections=[item]), check_depth=False)
            except SafeStop:
                continue
            candidates.append(item)
        return candidates

    def _choose_observation(self, current, poses, packet):
        c = self.config
        compatible = [pose for pose in poses if np.max(np.abs(pose[2:] - current[2:])) <= POSE_TOLERANCE
                      and np.linalg.norm(pose[:2] - current[:2]) <= c.max_travel_mm]
        if not compatible:
            raise CenterStop('WORKSPACE_LIMIT', 'No approved observation within the fixed-Z/R transit range')
        compatible.sort(key=lambda pose: np.linalg.norm(pose[:2] - current[:2]))
        candidates = self.target_candidates(packet)
        if candidates:
            try:
                self._validate_setup_move(current)
                if not all(np.max(np.abs(np.asarray(item['center_pixel'])
                                         - np.asarray(packet['image_size']) / 2)) <= 12.
                           for item in candidates):
                    for axis in np.eye(2):
                        self._probe_target(current, axis * c.initial_probe_mm, current[2:])
                return None
            except SafeStop:
                pass
        for pose in compatible:
            distance = np.linalg.norm(pose[:2] - current[:2])
            if distance <= POSE_TOLERANCE or distance + .35 > c.max_travel_mm:
                continue
            candidate = np.r_[pose[:2], current[2:]]
            try:
                self._validate_setup_move(candidate)
                return candidate
            except SafeStop:
                continue
        if np.max(np.abs(compatible[0] - current)) <= POSE_TOLERANCE:
            return None
        raise CenterStop('WORKSPACE_LIMIT', 'No approved observation pose has a valid XY path')

    def _fresh_setup_frame(self, stamp):
        deadline = time.monotonic() + self.config.target_timeout_sec
        while time.monotonic() < deadline:
            self.health()
            packet = self.packet(centering=True, after_stamp=stamp)
            if packet.get('rgb_stamp', 0.) > stamp:
                return packet
            time.sleep(.02)
        raise CenterStop('CAMERA_TIMEOUT', 'No fresh RGB frame after observation motion')

    def _validate_setup_move(self, target, *, homing=False):
        start, _ = self.health()
        if homing and np.max(np.abs(start - target)) > POSE_TOLERANCE:
            raise SafeStop('Guarded HOME is outside its verified start pose')
        if not self._workspace_contains(target, centering=True):
            raise SafeStop('Observation path exceeds the station workspace margin')
        self.config.check_geometry(start, target, centering=True)
        reply = self.node._wait_for_future(self.station.observation_validator.call_async(
            EvaluatePTPTrajectory.Request(target=target.tolist(), motion_type=2)), 2.)
        if not reply.is_valid:
            raise SafeStop('Observation path rejected: ' + reply.message)
        latest, _ = self.health()
        if np.max(np.abs(latest - start)) > .1:
            raise SafeStop('TCP moved during observation validation')
        self.validated_start, self.validated_target = start, target.copy()
        self.validated_at = time.monotonic()

    def _run(self, ticket, selection=None):
        try:
            if not self.node._mark_control_running(ticket):
                raise CenterStop('STOPPED', 'STOP arrived before START')
            if self.centering:
                if self.station is not None:
                    self._setup_station(selection)
                else:
                    self.center_settled_at = self.wait_settled()
                    self._center_ready(at_observation=True)
            self.controller.run()
        except Exception as exc:
            self.controller.reason = str(exc)
            if self.centering:
                state = getattr(exc, 'state', 'FAULT')
                if self.uncertain_motion:
                    self.controller.reason += '; motion stop unconfirmed, use physical E-STOP'
                self.controller.transition(state)
            else:
                self.controller.transition('SAFE_STOP')
            self.cancel()
        finally:
            self.enabled_until = 0.
            if self.uncertain_motion:
                self.node._fault_control_operation()
            elif self.centering and self.node._control_snapshot()['state'] == 'STOPPING':
                self.node._acknowledge_control_stop()
                if self.controller.state == 'STOPPING':
                    self.controller.reason = self.stop_reason
                    self.controller.transition(getattr(self, 'stop_state', 'STOPPED'))
            if self.pause_requested and not self.uncertain_motion and not self.centering:
                self.controller.transition('PAUSED')
            self.node._finish_control_operation(ticket)
            self.setup_motion = ''
            self.station_lease = None
            if self.centering:
                summary = self.controller.status()
                self.node.get_logger().info(
                    f"[AUTO_CENTER] {self.controller.state} "
                    f"corrections={summary['corrections']} stable_frames={summary['stable_frames']} "
                    f"travel_mm={summary['travel_mm']:.3f} tcp={summary['tcp_pose']} "
                    f"pixel_error={summary['pixel_error']} rgb_stamp={summary['rgb_stamp']} "
                    f"reason={self.controller.reason}")

    def stop(self, pause=False, reason='Operator STOP', state='STOPPED'):
        # Never wait on the worker's lock or on a pending send_goal response.
        with self.node._control_lock:
            self.stop_generation += 1
            self.enabled_until = 0.
            self.pause_requested = pause
            if not self.stop_reason:
                self.stop_reason = reason
                self.stop_state = state
            self.node._request_control_stop()
            if self.centering and self.active and self.controller.state != 'STOPPING':
                self.controller.transition('STOPPING')
        self.cancel()
        if not self.centering or not self.active:
            self.node._acknowledge_control_stop()
        if not self.active:
            self.controller.reason = reason
            self.controller.transition(state if self.centering or self.station is not None
                                       else ('PAUSED' if pause else 'STOP'))
        return {'requested': True, 'message': 'Stop requested; verify the final motion state'}

    def cancel(self):
        n = self.node
        n._vision_cancel_event.set()
        with n._goal_lock:
            handle = n._active_goal_handle
        if handle is not None:
            try:
                handle.cancel_goal_async()
            except Exception:
                self.uncertain_motion = True
                n._fault_control_operation()

    def shutdown(self):
        # Keep ROS spinning until cancellation/result callbacks can complete.
        self.stop(reason='Web interface shutdown')
        worker = self.worker
        if worker is not None:
            worker.join(timeout=self.config.motion_timeout_sec + 3.)
            if worker.is_alive():
                self.uncertain_motion = True
                self.node._fault_control_operation()

    def observe(self, after_stamp):
        if self.centering:
            return self.observe_center(after_stamp)
        # A median across three *post-settle* frames; never mix pre/post-motion
        # depths in a rolling filter, which would corrupt the learned Jacobian.
        deadline = time.monotonic() + self.config.target_timeout_sec
        values, poses = [], []
        prior_stamps = self.tracker.stamps
        while time.monotonic() < deadline:
            tcp, pose_received = self.health()
            packet = self.packet()
            rgb, depth = packet.get('rgb_stamp', 0.), packet.get('depth_stamp', 0.)
            if rgb <= max(after_stamp, prior_stamps[0]) or depth <= max(after_stamp, prior_stamps[1]):
                time.sleep(.01)
                continue
            # Require a new robot feedback sample for every stationary RGB-D frame.
            if poses and pose_received <= poses[-1][1]:
                time.sleep(.01)
                continue
            value = self.tracker.select(packet, self.ros_now(), after_stamp)
            values.append(value)
            poses.append((tcp, pose_received))
            self.last_packet = packet
            prior_stamps = self.tracker.stamps
            if np.max(np.ptp(np.array([p[0] for p in poses]), axis=0)) > .1:
                raise SafeStop('TCP is not stationary while sampling RGB-D')
            if len(values) >= self.config.stationary_samples:
                features = np.array([v[0] for v in values])
                if np.any(np.ptp(features, axis=0) > np.array([2., 2., 2.])):
                    raise SafeStop('Target/depth is unstable while robot is stationary')
                latest = values[-1]
                return Observation(np.median(features, axis=0), latest[1], tcp,
                                   latest[4], latest[5], latest[2], latest[3])
            time.sleep(.01)
        raise SafeStop('No fresh stationary RGB-D batch after motion')

    def wait_settled(self, *, after_result=False, stopping=False):
        self.controller.transition('STOPPING' if stopping else 'WAIT_SETTLED')
        n = self.node
        duration = self.config.center_stop_settle_sec
        started = time.monotonic()
        started_ros = self.ros_now()
        deadline = started + duration + self.config.feedback_timeout_sec * 3
        first_stamp = started
        last_stamp = started
        samples = 0
        reference = None
        while time.monotonic() < deadline:
            if not after_result:
                self.health()
            with n._goal_lock:
                pose = np.asarray(n._latest_tcp_pose, dtype=float)
                stamp = n._latest_tcp_pose_time
                native = n._latest_tcp_pose_source == n.tcp_pose_topic
                stamped_xyz = self.stamped_xyz
            if (native and pose.shape == (4,) and np.isfinite(pose).all() and stamp is not None
                    and 0 <= time.monotonic() - stamp <= self.config.feedback_timeout_sec
                    and stamp > last_stamp and stamped_xyz is not None
                    and stamped_xyz[2] == 'magician_base_link' and stamped_xyz[1] > started_ros
                    and 0 <= self.ros_now() - stamped_xyz[1] <= self.config.feedback_timeout_sec
                    and np.max(np.abs(pose[:3] - stamped_xyz[0])) <= .35):
                last_stamp = stamp
                if reference is None or np.max(np.abs(pose - reference)) > .1:
                    reference, first_stamp, samples = pose, stamp, 0
                samples += 1
                if samples >= 3 and stamp - first_stamp >= duration:
                    return self.ros_now()
            time.sleep(.01)
        raise CenterStop('MOTION_TIMEOUT', 'Could not verify stationary robot feedback')

    def observe_center(self, after_stamp):
        settled_at = self.center_settled_at
        after_stamp = max(after_stamp, settled_at)
        deadline = time.monotonic() + self.config.target_timeout_sec
        while time.monotonic() < deadline:
            tcp, _ = self.health()
            packet = self.packet(centering=True, after_stamp=settled_at)
            if packet.get('rgb_stamp', 0.) > max(after_stamp, self.tracker.stamps[0]):
                feature, reference, confidence, bbox, rgb, depth = self._center_target(
                    self.tracker, packet, settled_at)
                self.last_packet = packet
                return Observation(feature, reference, tcp, rgb, depth, confidence, bbox,
                                   packet.get('sequence'))
            time.sleep(.01)
        raise CenterStop('CAMERA_TIMEOUT', 'No fresh RGB exposure after arm settled')

    def probe_delta(self, observation, delta):
        return self._probe_target(observation.tcp, delta, self.controller.anchor[2:])

    def _probe_target(self, start, delta, fixed_zr):
        for signed_delta in (delta, -delta):
            target = np.r_[start[:2] + signed_delta, fixed_zr]
            try:
                self.config.check_geometry(start, target, centering=True)
            except SafeStop:
                continue
            if self._workspace_contains(target, centering=True):
                return signed_delta
        raise CenterStop('WORKSPACE_LIMIT', 'Both directions of the XY probe leave the surveyed workspace')

    def check(self, observation, target):
        current, _ = self.health()
        if np.linalg.norm(current - observation.tcp) > .15:
            raise SafeStop('TCP changed since observation')
        stamp = observation.rgb_stamp if self.centering else min(observation.rgb_stamp, observation.depth_stamp)
        if (self.ros_now() - stamp
                > self.config.target_timeout_sec):
            raise CenterStop('CAMERA_TIMEOUT', 'Observation expired before path validation')
        if self.centering and np.isfinite(observation.feature[2]):
            reserve = np.linalg.norm(current[:2] - target[:2]) + self.config.center_stop_margin_mm
            if observation.feature[2] <= self.config.stop_depth_mm + reserve:
                raise CenterStop('WORKSPACE_LIMIT', 'Target depth leaves insufficient clearance for this move')
        if self.centering and not np.array_equal(target[2:], self.controller.anchor[2:]):
            raise CenterStop('FAULT', 'Auto Center must hold the initial Z/R setpoint')
        try:
            self.config.check_geometry(current, target, centering=self.centering)
        except SafeStop as exc:
            raise CenterStop('WORKSPACE_LIMIT', str(exc)) from exc
        if not self._workspace_contains(target, centering=self.centering):
            raise CenterStop('WORKSPACE_LIMIT', 'Target outside existing workspace limits')
        if not self.validator.service_is_ready():
            raise SafeStop('Strict trajectory/collision validation unavailable')
        request = EvaluatePTPTrajectory.Request()
        request.target = [float(v) for v in target]
        request.motion_type = 2
        result = self.node._wait_for_future(self.validator.call_async(request), 2.)
        if not result.is_valid:
            raise CenterStop('WORKSPACE_LIMIT', 'Trajectory/collision rejected: ' + result.message)
        self.health()
        self.validated_target = np.array(target, dtype=float)
        self.validated_start = current.copy()
        self.validated_at = time.monotonic()

    def move(self, target, velocity, acceleration):
        n = self.node
        current, _ = self.health()
        admission_checked_at = time.monotonic()
        validation_time = self.validated_at
        if (time.monotonic() - self.validated_at > .3
                or not np.array_equal(target, self.validated_target)
                or np.linalg.norm(current - self.validated_start) > .15):
            raise SafeStop('Path validation expired or robot moved before dispatch')
        if self.centering and not self.setup_motion and (self.controller.anchor is None
                               or not np.array_equal(target[2:], self.controller.anchor[2:])):
            raise CenterStop('FAULT', 'Fixed Z/R setpoint was not verified before dispatch')
        self.validated_at = float('-inf')  # A validation authorizes one dispatch only.
        if (not np.isfinite([velocity, acceleration]).all()
                or not .01 <= velocity <= self.config.velocity_ratio
                or not .01 <= acceleration <= self.config.acceleration_ratio):
            raise SafeStop('Invalid visual servo speed limits')
        goal = PointToPoint.Goal()
        goal.motion_type = 100 if self.setup_motion == 'HOME' else 2
        goal.target_pose = [float(v) for v in target]
        goal.velocity_ratio, goal.acceleration_ratio = float(velocity), float(acceleration)
        # Serialize dispatch with the shared STOP flag. A late acceptance is
        # cancelled by the callback below, even if send_goal times out.
        abandoned = threading.Event()
        with n._control_lock:
            # Health was checked immediately above. Do not acquire telemetry or
            # job locks under the control lock: status/startup can take those in
            # the opposite order. Only the atomic STOP/ownership gate lives here.
            if (time.monotonic() - admission_checked_at > .05
                    or time.monotonic() - validation_time > .3
                    or time.monotonic() >= self.enabled_until
                    or n._vision_cancel_event.is_set() or n._operator_cancel_event.is_set()
                    or n._control_snapshot()['owner'] != OWNER):
                raise SafeStop('STOP, enable expiry or ownership loss before dispatch')
            generation = self.stop_generation
            self.uncertain_motion = True
            future = n.ptp_action.send_goal_async(goal)

        def accepted(done):
            try:
                handle = done.result()
            except Exception:
                self.uncertain_motion = True
                n._fault_control_operation()
                return
            if handle.accepted and (abandoned.is_set() or generation != self.stop_generation
                                    or n._vision_cancel_event.is_set()
                                    or time.monotonic() >= self.enabled_until):
                handle.cancel_goal_async()

        future.add_done_callback(accepted)
        try:
            handle = n._wait_for_future(future, 3.)
        except Exception as exc:
            abandoned.set()
            self.uncertain_motion = True
            self.cancel()
            if self.centering and isinstance(exc, TimeoutError):
                raise CenterStop('MOTION_TIMEOUT', 'Timed out waiting for PTP goal acceptance') from exc
            raise
        if not handle.accepted:
            self.uncertain_motion = False
            raise SafeStop('PTP server rejected the guarded MOVL')
        # Do not rely on ordering between the future's callbacks and the waiting
        # thread: STOP must see the handle before the first motion health check.
        with n._goal_lock:
            n._active_goal_handle = handle
        if generation != self.stop_generation or n._vision_cancel_event.is_set():
            self.cancel()
        self.uncertain_motion = True
        with n._integration_lock:
            n._observation_confirmed = False
        result_future = handle.get_result_async()
        deadline = time.monotonic() + self.config.motion_timeout_sec
        failure = None
        while not result_future.done() and time.monotonic() < deadline:
            try:
                self.health(allow_motion=True)
            except Exception as exc:
                if failure is None:
                    failure = exc
                    handle.cancel_goal_async()
            time.sleep(.02)
        if not result_future.done():
            self.uncertain_motion = True
            handle.cancel_goal_async()
            raise CenterStop('MOTION_TIMEOUT', 'Motion result timed out; control fault latched')
        result = result_future.result()
        if result.status not in (4, 5, 6):
            raise SafeStop('Motion result is not terminal; control fault latched')
        with n._goal_lock:
            n._active_goal_handle = None
        if self.centering:
            if result.status == 6:
                raise failure or CenterStop('FAULT', 'PTP aborted; inspect controller alarm and stop logs')
            self.center_settled_at = self.wait_settled(
                after_result=True, stopping=result.status == 5 or failure is not None
                or n._vision_cancel_event.is_set())
            self.uncertain_motion = False
            if failure is not None:
                raise failure
            self.health()
            if result.status != 4:
                raise CenterStop('FAULT', 'PTP canceled before completing its move')
            if self.setup_motion:
                pose, _ = self.health()
                if np.max(np.abs(pose - target)) > POSE_TOLERANCE:
                    raise CenterStop('FAULT', 'Measured TCP did not reach the approved setup pose')
            return self.center_settled_at
        self.uncertain_motion = False
        if failure is not None:
            raise failure
        if result.status != 4:
            raise SafeStop(f'PTP did not succeed (status {result.status})')
        # Core checks measured TCP travel after three stationary frames.
        self.health()
        return self.ros_now()

    def status(self):
        result = self.controller.status()
        try:
            tcp, _ = self.robot(allow_motion=self.active)
            result.update(robot_state='MOVING/VERIFYING' if self.active else 'IDLE', tcp_pose=tcp.tolist())
            blocker = ''
        except Exception as exc:
            result['robot_state'] = 'NOT_READY'
            blocker = str(exc)
        try:
            packet = self.packet()
            tracker = TargetTracker(self.config)
            tracker.previous = self.tracker.previous
            tracker.source = self.tracker.source
            feature, reference, confidence, bbox, rgb, depth = tracker.select(packet, self.ros_now())
            result.update(pixel_error=(feature[:2] - reference).tolist(), depth_mm=float(feature[2]),
                          target_center=feature[:2].tolist(), reference=reference.tolist(),
                          confidence=confidence, bbox=bbox, rgb_stamp=rgb, depth_stamp=depth,
                          image_size=packet['image_size'])
        except Exception as exc:
            blocker = blocker or str(exc)
            result.update(pixel_error=None, depth_mm=None, bbox=None, target_center=None)
        result.update(active=self.active, enabled=time.monotonic() < self.enabled_until,
                      enable_remaining_sec=max(0., self.enabled_until - time.monotonic()),
                      control=self.node._control_snapshot(),
                      blocker=blocker, calibration_required=False, grasp_enabled=False)
        return result

    def center_status(self):
        n = self.node
        control = n._control_snapshot()
        active = self.centering and self.active
        result = (self.controller.status() if self.centering or self.controller.state == 'STOPPED'
                  else {'servo_state': 'IDLE'})
        result.update(active=active, control=control, target_locked=active and self.tracker.previous is not None,
                      mode='SIMULATION' if n.get_parameter('use_sim_time').value else 'HARDWARE',
                      motion_ready=n.ptp_action.server_is_ready(), blocker='')
        with n._goal_lock:
            tcp, stamp = n._latest_tcp_pose, n._latest_tcp_pose_time
            connected = (tcp is not None and stamp is not None
                         and n._latest_tcp_pose_source == n.tcp_pose_topic
                         and 0 <= time.monotonic() - stamp <= self.config.feedback_timeout_sec)
        result.update(hardware_connected=connected, tcp_pose=tcp if connected else None)
        if self.station is not None:
            result['station'] = station = self.station.status()
            if not active:
                result['blocker'] = station['blocker']
        elif not active:
            try:
                if control['state'] != 'IDLE':
                    raise SafeStop('Robot control is busy or faulted; inspect hardware and service logs')
                self._center_ready(at_observation=True)
            except SafeStop as exc:
                result['blocker'] = str(exc)
        result.update(target_center=None, bbox=None, pixel_error=None, depth_mm=None)
        try:
            packet = self.packet(centering=True)
            if not 0 <= self.ros_now() - packet.get('rgb_stamp', 0.) <= self.config.target_timeout_sec:
                raise CenterStop('CAMERA_TIMEOUT', 'RGB source timestamp is stale')
            result.update(rgb_stamp=packet['rgb_stamp'], image_size=packet['image_size'],
                          preview_jpeg=packet['preview_jpeg'], candidates=[])
            # Return only fresh, eligible boxes from the same exposure as the preview.
            for item in packet['detections']:
                try:
                    value = self._center_target(TargetTracker(self.config, centering=True),
                                                dict(packet, detections=[item]), check_depth=False)
                except SafeStop:
                    continue
                result['candidates'].append({'bbox': value[3], 'center': value[0][:2].tolist()})
            if self.centering and self.tracker.previous is not None:
                feature, reference, confidence, bbox, _, depth = self._center_target(
                    self.tracker.fork(), packet, check_depth=False)
                result.update(bbox=bbox, target_center=feature[:2].tolist(),
                              pixel_error=(feature[:2] - reference).tolist(),
                              depth_mm=float(feature[2]) if depth else None)
        except SafeStop as exc:
            if not active and not result['blocker'] and 'preview_jpeg' not in result:
                result['blocker'] = str(exc)
        return result
