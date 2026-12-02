"""Read-only station discovery and an operator-attested station profile."""
from dataclasses import asdict, replace
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import tempfile
import threading
import time

import numpy as np
import yaml
from orbbec_camera_msgs.srv import GetDeviceInfo
from dobot_msgs.srv import EvaluatePTPTrajectory
from rcl_interfaces.srv import GetParameters
from rclpy.parameter import parameter_value_to_python

from dobot_vision_yolo.auto_center import CenterStop, MIN_STEP_MM
from dobot_vision_yolo.visual_servo_controller import SafeStop


ROBOT_TOPICS = {
    'dobot_TCP': 'geometry_msgs/msg/PoseStamped',
    'dobot_pose_raw': 'std_msgs/msg/Float64MultiArray',
    'joint_states': 'sensor_msgs/msg/JointState',
    'dobot_joint_states': 'sensor_msgs/msg/JointState',
    'dobot_alarms': 'dobot_msgs/msg/DobotAlarmCodes',
    'dobot_hardware_identity': 'std_msgs/msg/String',
}
CAMERA_TOPICS = {
    'rgb': ('color/image_raw', 'sensor_msgs/msg/Image'),
    'depth': ('depth/image_raw', 'sensor_msgs/msg/Image'),
    'info': ('color/camera_info', 'sensor_msgs/msg/CameraInfo'),
}
AXES = tuple(f'axis_{i}_range' for i in range(1, 5))
VALIDATOR_PARAMETERS = (*AXES, 'enable_collision_check', 'detect_ground_collision',
                        'collision_step_mm', 'collision_joint_step_deg')
PROFILE_FIELDS = (
    'free_volume_min_mm', 'free_volume_max_mm', 'assembly_radius_mm', 'clearance_mm',
    'stop_depth_mm', 'center_stop_margin_mm', 'center_stop_settle_sec',
    'velocity_ratio', 'acceleration_ratio', 'initial_probe_mm', 'max_step_mm',
    'max_travel_mm', 'max_iterations', 'center_allow_rgb_only',
)


def discover_camera(services, topics):
    camera_type = 'orbbec_camera_msgs/srv/GetDeviceInfo'
    candidates = [name for name, types in services
                  if name.endswith('/get_device_info') and camera_type in types]
    if len(candidates) != 1:
        raise SafeStop('Expected one Orbbec device-info service. Found ' + (', '.join(candidates) or 'none'))
    service = candidates[0]
    namespace = service.rsplit('/', 1)[0]
    matches = {key: f'{namespace}/{suffix}' for key, (suffix, _) in CAMERA_TOPICS.items()}
    for key in ('rgb', 'info'):
        if CAMERA_TOPICS[key][1] not in topics.get(matches[key], []):
            raise SafeStop(f'Missing Orbbec {key} interface {matches[key]}')
    return service, matches


def fingerprint(binding):
    return hashlib.sha256(json.dumps(binding, sort_keys=True, allow_nan=False).encode()).hexdigest()


def finite_pose(pose):
    value = np.asarray(pose, dtype=float)
    if value.shape != (4,) or not np.isfinite(value).all():
        raise ValueError('Invalid observed TCP or joint vector')
    return value


class StationProfile:
    def __init__(self, path):
        self.path = Path(path)
        self.last_read = None
        self.data = None
        self.error = 'Commission the station and save its measured profile'
        self.lock = threading.RLock()

    def load(self):
        with self.lock:
            return self._load()

    def _load(self):
        try:
            stamp = self.path.stat()
            key = (stamp.st_mtime_ns, stamp.st_ino, stamp.st_size)
            if key == self.last_read:
                return self.data
            if stamp.st_size > 65536:
                raise ValueError('Profile exceeds 64 KiB')
            self.last_read = key
            data = yaml.safe_load(self.path.read_text())
            if (not isinstance(data, dict) or data.get('version') != 1
                    or data.get('status') not in ('VERIFIED', 'INVALIDATED')):
                raise ValueError('Unsupported station profile schema')
            self.data, self.error = data, ''
        except FileNotFoundError:
            self.last_read = self.data = None
            self.error = 'Commission the station and save its measured profile'
        except (OSError, ValueError, yaml.YAMLError) as exc:
            self.data, self.error = None, f'Station profile unreadable: {exc}'
        return self.data

    def save(self, data):
        with self.lock:
            self._save(data)

    def _save(self, data):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix='.station-', dir=self.path.parent)
        try:
            with os.fdopen(fd, 'w') as stream:
                yaml.safe_dump(data, stream, sort_keys=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
        finally:
            Path(temporary).unlink(missing_ok=True)
        self.last_read = None


class AutoStation:
    def __init__(self, node, servo, profile_path):
        self.node, self.servo = node, servo
        self.base_config = servo.config
        self.profile = StationProfile(profile_path)
        self.robot_identity = None
        self.camera_info = None
        self.validated_params = None
        self.pending = {}
        self.camera_client = None
        self.camera_service = None
        self.parameter_client = None
        self.validator_node = None
        self.home_client = None
        self.home_node = None
        self.home_settings = None
        self.binding = None
        self.discovery_error = 'Waiting for ROS interface discovery'
        self.graph_stamp = 0.
        self.interfaces = {}
        self.session_fault = ''
        self.started = False
        self.profile_generation = 0
        self.observation_validator = node.create_client(
            EvaluatePTPTrajectory, 'dobot_observation_validation_service')

    def identity_received(self, msg):
        data = self.node._parse_json_message(msg.data, 'Dobot identity')
        previous = self.robot_identity
        self.robot_identity = (time.monotonic(), data)
        if (data.get('error') or (previous and (
                data.get('serial') != previous[1].get('serial')
                or data.get('uptime_ms', -1) < previous[1].get('uptime_ms', -1)))):
            self.mark_home_unknown()
            if self.started:
                self.session_fault = 'Dobot identity or device clock changed. Inspect and press START SYSTEM'

    def mark_home_unknown(self):
        with self.node._goal_lock:
            self.node._homing_confirmed = False

    def _poll_call(self, key, client, request):
        now = time.monotonic()
        if key in self.pending:
            issued, future = self.pending[key]
            if future.done():
                del self.pending[key]
                return future.result()
            if now - issued > 2.:
                client.remove_pending_request(future)
                future.cancel()
                del self.pending[key]
            return None
        if client.service_is_ready():
            self.pending[key] = (now, client.call_async(request))
        return None

    def _unique_topic(self, topics, name, message_type, *, required=True):
        if message_type not in topics.get(name, []):
            if required:
                raise SafeStop(f'Missing ROS topic {name} ({message_type})')
            return
        endpoints = self.node.get_publishers_info_by_topic(name)
        if len(endpoints) != 1 or endpoints[0].topic_type != message_type:
            labels = [f'{endpoint.node_namespace}/{endpoint.node_name}' for endpoint in endpoints]
            raise SafeStop(f'Ambiguous publishers for {name}: {labels}')

    def poll(self):
        """Timer callback. Queries graph, camera info and ROS parameters only."""
        n = self.node
        try:
            topics = dict(n.get_topic_names_and_types())
            services = n.get_service_names_and_types()
            self._poll_home()
            for name, message in ROBOT_TOPICS.items():
                actual = n.resolve_topic_name(n.tcp_pose_topic if name == 'dobot_pose_raw' else name)
                self._unique_topic(topics, actual, message)
            for name, message in (
                    ('dobot_homing_service', 'dobot_msgs/srv/ExecuteHomingProcedure'),
                    ('dobot_observation_validation_service', 'dobot_msgs/srv/EvaluatePTPTrajectory'),
                    ('dobot_visual_servo_validation_service', 'dobot_msgs/srv/EvaluatePTPTrajectory')):
                actual = n.resolve_service_name(name)
                if message not in dict(services).get(actual, []):
                    raise SafeStop(f'Missing ROS service {actual}')
            # Hidden action services are visible through the action graph; find
            # providers explicitly to reject two servers with the same name.
            self._unique_motion_servers()
            camera_service, camera_topics = discover_camera(services, topics)
            for key, actual in camera_topics.items():
                self._unique_topic(topics, actual, CAMERA_TOPICS[key][1], required=key != 'depth')
            rgb_topic = n.resolve_topic_name(n.camera_raw_topic)
            if camera_topics['rgb'] != rgb_topic:
                raise SafeStop(f'Discovered {camera_topics["rgb"]}; RGB pipeline is bound to {rgb_topic}')
            self._unique_topic(topics, '/dobot_vision/auto_center_rgb', 'std_msgs/msg/String')
            namespace = camera_service.rsplit('/', 1)[0]
            if self.camera_service != camera_service:
                if self.camera_client is not None:
                    n.destroy_client(self.camera_client)
                self.pending.pop('camera', None)
                self.camera_client = n.create_client(GetDeviceInfo, camera_service)
                self.camera_service, self.camera_info = camera_service, None
            camera = self._poll_call('camera', self.camera_client, GetDeviceInfo.Request())
            if camera is not None:
                info = camera.info
                self.camera_info = (time.monotonic(), {
                    'serial': info.serial_number, 'firmware': info.firmware_version,
                    'hardware': info.hardware_version, 'model': info.name,
                }) if camera.success and info.serial_number else None

            validator_nodes = []
            validator_service = n.resolve_service_name('dobot_visual_servo_validation_service')
            for name, ns in n.get_node_names_and_namespaces():
                if any(service == validator_service for service, _ in
                       n.get_service_names_and_types_by_node(name, ns)):
                    validator_nodes.append(f'{ns.rstrip("/")}/{name}')
            if len(validator_nodes) != 1:
                raise SafeStop(f'Expected one trajectory validator. Found {validator_nodes}')
            if self.validator_node != validator_nodes[0]:
                if self.parameter_client is not None:
                    n.destroy_client(self.parameter_client)
                self.pending.pop('parameters', None)
                self.validator_node = validator_nodes[0]
                self.parameter_client = n.create_client(GetParameters, self.validator_node + '/get_parameters')
                self.validated_params = None
            parameters = self._poll_call(
                'parameters', self.parameter_client, GetParameters.Request(names=list(VALIDATOR_PARAMETERS)))
            if parameters is not None:
                self.validated_params = (time.monotonic(), dict(zip(
                    VALIDATOR_PARAMETERS, map(parameter_value_to_python, parameters.values))))
            self.interfaces = {'camera': camera_topics, 'orbbec_device_info': camera_service,
                               'ptp': n.resolve_topic_name('PTP_action'), 'validator': validator_service,
                               'firmware_home': n.resolve_service_name('dobot_homing_service')}
            self.graph_stamp = time.monotonic()
            self.discovery_error = ''
            self.binding = self._binding(namespace)
        except Exception as exc:
            self.discovery_error, self.binding = str(exc), None
        if self.started:
            try:
                self.servo.robot(centering=True, require_home=False, require_workspace=False,
                                 allow_motion=True)
            except CenterStop as exc:
                self.session_fault = str(exc)
                self.mark_home_unknown()

    def _poll_home(self):
        n = self.node
        home_service = n.resolve_service_name('dobot_homing_service')
        home_nodes = [f'{ns.rstrip("/")}/{name}' for name, ns in n.get_node_names_and_namespaces()
                      if any(service == home_service for service, _ in
                             n.get_service_names_and_types_by_node(name, ns))]
        if len(home_nodes) != 1:
            raise SafeStop(f'Expected one firmware HOME provider. Found {home_nodes}')
        if self.home_node != home_nodes[0]:
            if self.home_client is not None:
                n.destroy_client(self.home_client)
            self.pending.pop('home', None)
            self.home_node = home_nodes[0]
            self.home_client = n.create_client(GetParameters, self.home_node + '/get_parameters')
            self.home_settings = None
        home = self._poll_call(
            'home', self.home_client,
            GetParameters.Request(names=['homing_position']))
        if home is not None:
            value, = home.values
            pose = finite_pose(parameter_value_to_python(value))
            self.home_settings = (time.monotonic(), pose.tolist())

    def firmware_home_pose(self):
        data = self.home_settings
        if data is None or time.monotonic() - data[0] > 5.:
            raise SafeStop('Waiting for the live firmware HOME endpoint configuration')
        return finite_pose(data[1])

    def _unique_motion_servers(self):
        from rclpy.action import get_action_server_names_and_types_by_node
        actual = self.node.resolve_topic_name('PTP_action')
        servers = []
        for name, ns in self.node.get_node_names_and_namespaces():
            if any(action == actual and 'dobot_msgs/action/PointToPoint' in types for action, types
                   in get_action_server_names_and_types_by_node(self.node, name, ns)):
                servers.append(f'{ns.rstrip("/")}/{name}')
        if len(servers) != 1:
            raise SafeStop(f'Expected one {actual} server. Found {servers}')

    def _binding(self, namespace):
        now = time.monotonic()
        if any(value is None or now - value[0] > 5.
               for value in (self.robot_identity, self.camera_info, self.validated_params, self.home_settings)):
            raise SafeStop('Waiting for fresh Dobot identity, Orbbec device info and joint-limit parameters')
        robot = self.robot_identity[1]
        camera = self.camera_info[1]
        settings = self.validated_params[1]
        if not robot.get('serial') or not robot.get('firmware') or not camera.get('firmware'):
            raise SafeStop('Waiting for robot and Orbbec serial/firmware')
        if (settings.get('enable_collision_check') is not True
                or settings.get('detect_ground_collision') is not True
                or any(not settings.get(axis) or len(settings[axis]) != 2
                       or not settings[axis][0] < settings[axis][1] for axis in AXES)):
            raise SafeStop('Validator must report joint limits, collision and ground checks')
        health = self.node.camera_health_runtime_status()
        usb = health.get('usb', {})
        if (health.get('age_sec') is None or health['age_sec'] > 2.
                or not usb.get('identity_valid') or not usb.get('superspeed')
                or usb.get('camera_identity') != camera['serial']
                or health.get('ldp_protection_active') is not False):
            raise SafeStop('Orbbec USB identity, SuperSpeed or protection status is unverified')
        packet = self.servo.packet(centering=True)
        if packet.get('rgb_source_topic') != self.interfaces['camera']['rgb']:
            raise SafeStop('The RGB detector source differs from the discovered Orbbec camera')
        if not 0 <= self.servo.ros_now() - packet.get('rgb_stamp', 0.) <= self.base_config.target_timeout_sec:
            raise SafeStop('Waiting for a fresh Orbbec RGB detection frame')
        width, height = packet['image_size']
        if min(width, height) <= 0 or not packet.get('rgb_frame_id'):
            raise SafeStop('Invalid camera resolution or optical frame')
        workspace = asdict(self.node._safety().config)
        return {'robot': {key: robot[key] for key in ('serial', 'firmware')},
                'camera': dict(camera, namespace=namespace, resolution=[width, height],
                               frame=packet['rgb_frame_id']),
                'tool': os.environ.get('MAGICIAN_TOOL', ''),
                'rail': os.environ.get('MAGICIAN_RAIL_IN_USE', 'false'),
                'workspace_guard': workspace, 'joint_limits': settings,
                'ptp': self.interfaces['ptp'], 'firmware_home': list(self.home_settings[1] or []),
                'application_limits': fingerprint(asdict(self.base_config))}

    def start(self):
        if self.servo.active or self.node._operation_is_active():
            raise SafeStop('Wait for active motion to finish before rechecking the station')
        self.started = True
        if self.binding is not None and self.node._control_snapshot()['state'] != 'FAULT':
            self.servo.robot(centering=True, require_home=False, require_workspace=False)
            self.session_fault = ''
        return self.status()

    def verify_observed_home(self, stop_generation, before):
        """After legacy HOME acknowledgment, require the measured endpoint at rest."""
        target = self.firmware_home_pose()
        deadline = time.monotonic() + 20.
        first, previous = None, None
        ever_off_target = before is not None and np.max(np.abs(before - target)) > .2
        duration = .5
        try:
            duration = max(duration, self.resolve_profile()[1].center_stop_settle_sec)
        except (SafeStop, KeyError, ValueError, TypeError):
            pass
        while time.monotonic() < deadline and self.servo.stop_generation == stop_generation:
            try:
                tcp, sample = self.servo.robot(
                    centering=True, require_home=False, require_workspace=False, allow_startup=True)
                if np.max(np.abs(tcp - target)) <= .2:
                    if first is None or np.max(np.abs(previous - tcp)) > .1:
                        first, previous = sample, tcp.copy()
                    if ever_off_target and sample - first >= duration:
                        return True
                else:
                    first = None
                    ever_off_target = True
            except CenterStop:
                return False
            time.sleep(.03)
        return False

    def status(self):
        profile = self.profile.load()
        readiness = {'HARDWARE_READY': False, 'CAMERA_READY': False, 'STATION_READY': False,
                     'MOTION_READY': False, 'TARGET_READY': False, 'AUTO_CENTER_READY': False}
        blocker = ''
        try:
            tcp, _ = self.servo.robot(
                centering=True, require_home=False, require_workspace=False, allow_motion=True)
            readiness['HARDWARE_READY'] = True
            readiness['MOTION_READY'] = (self.node.ptp_action.server_is_ready()
                                         and self.servo.validator.service_is_ready()
                                         and self.observation_validator.service_is_ready())
            packet = self.servo.packet(centering=True)
            readiness['CAMERA_READY'] = (self.binding is not None)
            freshness = self.servo.ros_now() - packet.get('rgb_stamp', 0.)
            readiness['TARGET_READY'] = (0 <= freshness <= self.base_config.target_timeout_sec
                                         and bool(self.servo.target_candidates(packet)))
            if self.session_fault:
                raise SafeStop(self.session_fault)
            profile, config, poses = self.resolve_profile()
            readiness['STATION_READY'] = True
            config.check_geometry(tcp, tcp, centering=True)
            can_reference = self.node._homing_confirmed or (
                os.environ.get('DOBOT_GUARDED_HOME') == '1' and bool(profile.get('reference_pose'))
                and np.max(np.abs(tcp - profile['reference_pose'])) <= .2)
            can_observe = any(np.max(np.abs(pose[2:] - tcp[2:])) <= .2
                              and np.linalg.norm(pose[:2] - tcp[:2]) <= config.max_travel_mm
                              for pose in poses)
            idle = self.node._control_snapshot()['state'] == 'IDLE'
            readiness['AUTO_CENTER_READY'] = (readiness['MOTION_READY'] and self.started
                                              and can_reference and can_observe and idle)
            if not can_reference:
                blocker = 'Firmware HOME requires the station operator; capture a verified HOME/observation pose to enable guarded reference positioning'
            elif not can_observe:
                blocker = 'Use the approved operator path to an observation height and range'
            if not self.started:
                blocker = 'Press START SYSTEM to review the station'
        except (SafeStop, ValueError, TypeError, KeyError) as exc:
            blocker = str(exc)
        state = next((name for name in reversed(readiness) if readiness[name]), 'CHECK_HARDWARE')
        if self.session_fault or self.node._control_snapshot()['state'] == 'FAULT':
            state = 'FAULT'
        elif self.binding is not None and not readiness['STATION_READY']:
            state = 'COMMISSIONING_REQUIRED'
        return {'state': state, 'checks': readiness, 'blocker': blocker,
                'interfaces': self.interfaces, 'binding': self.binding,
                'profile_status': profile.get('status') if profile else 'MISSING',
                'verification_utc': profile.get('verified_utc') if profile else None,
                'homed': self.node._homing_confirmed}

    def resolve_profile(self):
        binding = self.binding
        if binding is None or time.monotonic() - self.graph_stamp > 2.:
            raise CenterStop('CHECK_HARDWARE', self.discovery_error or 'ROS graph lease expired')
        profile = self.profile.load()
        if not profile:
            raise CenterStop('COMMISSIONING_REQUIRED', self.profile.error)
        if profile['status'] != 'VERIFIED':
            raise CenterStop('COMMISSIONING_REQUIRED', 'Station profile was invalidated after a physical change')
        if profile.get('binding_sha256') != fingerprint(binding):
            raise CenterStop('COMMISSIONING_REQUIRED', 'Hardware, stream or motion configuration differs from the verified profile')
        if (binding.get('tool', 'suction_cup') != 'suction_cup'
                or binding.get('rail', 'false') != 'false'):
            raise CenterStop('COMMISSIONING_REQUIRED', 'This profile requires the fixed suction-cup assembly')
        if profile['motion'].get('center_allow_rgb_only') is not True:
            camera = self.node.camera_health_runtime_status()
            if not camera.get('streams', {}).get('depth', {}).get('fresh'):
                raise CenterStop('CAMERA_TIMEOUT', 'Fresh depth is required by this station profile')
        fields = {key: profile['motion'][key] for key in PROFILE_FIELDS}
        config = replace(self.base_config, **fields, geometry_confirmed=True,
                         center_commissioned=True, center_evidence=profile['evidence'])
        poses = [finite_pose(pose) for pose in profile['observation_poses']]
        if (not poses or not config.center_evidence or config.initial_probe_mm < MIN_STEP_MM
                or config.center_stop_margin_mm <= 0
                or not 0 < config.center_stop_settle_sec < config.enable_timeout_sec):
            raise CenterStop('COMMISSIONING_REQUIRED', 'Verified observation and motion limits are incomplete')
        for pose in poses:
            config.check_geometry(pose, pose, centering=True)
        if profile.get('reference_pose') is not None:
            reference = finite_pose(profile['reference_pose'])
            if not any(np.array_equal(reference, pose) for pose in poses):
                raise CenterStop('COMMISSIONING_REQUIRED', 'Home reference is not an approved observation pose')
        return profile, config, poses

    def plan(self, payload):
        """Validate measured inputs and current reachability without dispatching motion."""
        n = self.node
        if self.binding is None:
            raise SafeStop(self.discovery_error)
        binding = self.binding
        if (binding['tool'] != 'suction_cup' or binding['rail'] != 'false'
                or not binding['workspace_guard']['allow_real_motion']):
            raise SafeStop('Verify suction cup, fixed base and workspace real-motion authorization')
        evidence = str(payload.get('evidence', '')).strip()
        if not evidence:
            raise ValueError('Enter the approved station inspection and stop-test evidence reference')
        fields = {}
        for key in PROFILE_FIELDS:
            if key not in payload:
                raise ValueError(f'Missing verified measurement or limit: {key}')
            fields[key] = payload[key]
            if key not in ('center_allow_rgb_only', 'free_volume_min_mm', 'free_volume_max_mm'):
                if type(fields[key]) not in (int, float) or not np.isfinite(fields[key]):
                    raise ValueError(f'Enter a finite measured number for {key}')
        for key in ('free_volume_min_mm', 'free_volume_max_mm'):
            value = np.array(fields[key], dtype=float)
            if value.shape != (3,) or not np.isfinite(value).all():
                raise ValueError(f'Expected three finite base-frame coordinates for {key}')
            fields[key] = value.tolist()
        if type(fields['center_allow_rgb_only']) is not bool:
            raise ValueError('RGB-only approval must be explicit')
        config = replace(self.base_config, **fields, geometry_confirmed=True,
                         center_commissioned=True, center_evidence=evidence)
        if (config.center_stop_margin_mm <= 0
                or not 0 < config.center_stop_settle_sec < config.enable_timeout_sec
                or config.initial_probe_mm < MIN_STEP_MM
                or config.max_travel_mm < config.initial_probe_mm + .35):
            raise ValueError('Verify stop distance, settle time and effective probe/travel limits')
        pose = self._stationary_commissioning_pose(config)
        from dobot_vision_yolo.visual_servo_controller import TargetTracker
        tracker = TargetTracker(config, centering=True)
        packet = self.servo.packet(centering=True)
        candidates = self.servo.target_candidates(packet, config=config)
        if not candidates:
            raise SafeStop('Capture an observation pose with a visible test target')
        if not config.center_allow_rgb_only:
            for item in candidates:
                value = self.servo._center_target(tracker.fork(), dict(packet, detections=[item]),
                                                  check_depth=False)
                if np.isfinite(value[0][2]) and value[0][2] > config.stop_depth_mm + config.max_step_mm:
                    break
            else:
                raise SafeStop('No registered test-target depth with enough clearance')
        config.check_geometry(pose, pose, centering=True)
        workspace = n._safety().config.workspace
        if not n._safety().config.allow_real_motion:
            raise SafeStop('The existing workspace guard must authorize the station')
        probes = []
        reserve = np.r_[config.center_stop_margin_mm * np.ones(2), 0., 0.]
        if not all(workspace.contains(point) for point in (pose - reserve, pose + reserve)):
            raise SafeStop('Measured observation pose has insufficient workspace stopping margin')
        for axis in np.eye(2):
            for sign in (1., -1.):
                target = pose + np.r_[axis * sign * config.initial_probe_mm, 0., 0.]
                if not all(workspace.contains(point) for point in (target - reserve, target + reserve)):
                    continue
                try:
                    config.check_geometry(pose, target, centering=True)
                except SafeStop:
                    continue
                request = EvaluatePTPTrajectory.Request(target=target.tolist(), motion_type=2)
                reply = n._wait_for_future(self.servo.validator.call_async(request), 2.)
                if reply.is_valid:
                    probes.append(target.tolist())
                    break
            else:
                raise SafeStop('No verified reachability margin for one XY probe axis')
        latest, _ = self.servo.robot(centering=True, require_workspace=False)
        if np.max(np.abs(latest - pose)) > .1 or self.binding != binding:
            raise SafeStop('Station or robot pose changed during read-only checks')
        reference_pose = None
        if payload.get('reference_verified') is True:
            home = finite_pose(binding['firmware_home'])
            if np.max(np.abs(home - pose)) > .2:
                raise SafeStop('Capture the reference at the measured firmware HOME endpoint')
            reference_pose = pose.tolist()
        return {'version': 1, 'status': 'VERIFIED', 'evidence': evidence,
                'reference_pose': reference_pose,
                'binding_sha256': fingerprint(binding), 'binding': binding,
                'motion': fields, 'observation_poses': [pose.tolist()],
                'probes': probes, 'verified_utc': datetime.now(timezone.utc).isoformat()}

    def _stationary_commissioning_pose(self, config):
        origin, first = self.servo.robot(centering=True, require_workspace=False)
        last, count = first, 1
        deadline = time.monotonic() + config.center_stop_settle_sec + config.feedback_timeout_sec
        while time.monotonic() < deadline:
            pose, sample = self.servo.robot(centering=True, require_workspace=False)
            if np.max(np.abs(pose - origin)) > .1:
                raise SafeStop('Robot moved during observation-pose capture')
            if sample > last:
                last, count = sample, count + 1
                if count >= 3 and sample - first >= config.center_stop_settle_sec:
                    return pose
            time.sleep(.02)
        raise SafeStop('Could not capture the observation pose from fresh stationary feedback')

    def commission(self, payload):
        if not isinstance(payload, dict):
            raise ValueError('Expected a commissioning form')
        if not self.node._motion_admission_lock.acquire(blocking=False):
            raise SafeStop('Wait until the pending motion or HOME request finishes')
        try:
            return self._commission(payload)
        finally:
            self.node._motion_admission_lock.release()

    def _commission(self, payload):
        generation = self.profile_generation
        if self.servo.active or self.node._operation_is_active():
            raise SafeStop('Stop existing operations before commissioning')
        result = self.plan(payload)
        if payload.get('save') is not True:
            return {'poses': result['observation_poses'], 'probes': result['probes'],
                    'joint_limits': result['binding']['joint_limits'],
                    'tests': ['Survey full-arm and assembly clearance', 'Measure software STOP and settling',
                              'Test physical E-STOP', 'Check fixed-Z RGB-only clearance if requested']}
        required = ('workspace_verified', 'stop_verified', 'mount_verified', 'observation_verified')
        if any(payload.get(key) is not True for key in required):
            raise ValueError('Verify physical workspace, mount, STOP/E-STOP and observation before saving')
        prior = self.profile.load()
        if prior and prior.get('status') == 'VERIFIED' and all(
                prior.get(key) == result[key] for key in ('binding_sha256', 'motion', 'evidence')):
            if result['reference_pose'] is None:
                result['reference_pose'] = prior.get('reference_pose')
            prior_poses = list(prior['observation_poses'])
            pose = result['observation_poses'][0]
            if not any(np.max(np.abs(finite_pose(p) - pose)) <= .2 for p in prior_poses):
                prior_poses.append(pose)
            result['observation_poses'] = prior_poses
        with self.profile.lock:
            if generation != self.profile_generation:
                raise SafeStop('Station changed during commissioning. Review the measurements again')
            self.profile.save(result)
        return {'saved': True, 'poses': result['observation_poses']}

    def invalidate(self):
        if self.servo.active:
            self.servo.stop(reason='Station profile invalidated after a physical change')
        with self.profile.lock:
            self.profile_generation += 1
            self.started = False
            profile = self.profile.load()
            if profile:
                self.profile.save(dict(profile, status='INVALIDATED'))
        return {'invalidated': True}
