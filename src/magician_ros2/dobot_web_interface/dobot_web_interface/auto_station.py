"""Read-only station discovery and an operator-attested station profile."""
from dataclasses import asdict, replace
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import secrets
import tempfile
import threading
import time

import numpy as np
import yaml
from orbbec_camera_msgs.srv import GetDeviceInfo
from dobot_msgs.srv import EvaluatePTPTrajectory
from rcl_interfaces.srv import GetParameters
from rclpy.action import get_action_names_and_types, get_action_server_names_and_types_by_node
from rclpy.parameter import parameter_value_to_python

from dobot_vision_yolo.auto_center import CenterStop, MIN_STEP_MM, POSE_TOLERANCE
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
        self.hardware_seen = False
        self.commissioning_review = None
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
            if self.hardware_seen:
                self.session_fault = 'Dobot identity or device clock changed. Inspect and recheck the station'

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
                attribute = {'camera': 'camera_info', 'parameters': 'validated_params',
                             'home': 'home_settings'}[key]
                setattr(self, attribute, None)
                raise SafeStop(f'ROS discovery timed out waiting for {client.srv_name}')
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
            robot_topics = {name: n.resolve_topic_name(n.tcp_pose_topic if name == 'dobot_pose_raw' else name)
                            for name in ROBOT_TOPICS}
            ptp = n.resolve_topic_name('PTP_action')
            self.interfaces = {
                'robot': {actual: ROBOT_TOPICS[name] in topics.get(actual, [])
                          for name, actual in robot_topics.items()},
                'ptp': ptp,
                'ptp_detected': 'dobot_msgs/action/PointToPoint' in dict(get_action_names_and_types(n)).get(ptp, []),
                'orbbec_device_services': [name for name, types in services
                                           if 'orbbec_camera_msgs/srv/GetDeviceInfo' in types],
            }
            camera_error = ''
            try:
                camera_service, camera_topics = self._poll_camera(services, topics)
                self.interfaces = dict(self.interfaces, camera=camera_topics, orbbec_device_info=camera_service)
            except SafeStop as exc:
                camera_error = str(exc)
            self._poll_home()
            for name, message in ROBOT_TOPICS.items():
                self._unique_topic(topics, robot_topics[name], message)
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
            if camera_error:
                raise SafeStop(camera_error)

            validator_service = n.resolve_service_name('dobot_visual_servo_validation_service')
            observation_service = n.resolve_service_name('dobot_observation_validation_service')
            providers = {service: [] for service in (validator_service, observation_service)}
            for name, ns in n.get_node_names_and_namespaces():
                for service, _ in n.get_service_names_and_types_by_node(name, ns):
                    if service in providers:
                        providers[service].append(f'{ns.rstrip("/")}/{name}')
            validator_nodes = providers[validator_service]
            if len(validator_nodes) != 1 or providers[observation_service] != validator_nodes:
                raise SafeStop(f'Expected one shared trajectory validator. Found {providers}')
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
            self.interfaces = dict(self.interfaces, validator=validator_service, observation_validator=observation_service,
                                   firmware_home=n.resolve_service_name('dobot_homing_service'))
            self.binding = self._binding(camera_service.rsplit('/', 1)[0])
            self.graph_stamp = time.monotonic()
            self.discovery_error = ''
        except Exception as exc:
            self.discovery_error, self.binding = str(exc), None
        try:
            self.servo.robot(centering=True, require_home=False, require_workspace=False,
                             allow_motion=True)
            self.hardware_seen = True
        except CenterStop as exc:
            if self.hardware_seen:
                self.session_fault = str(exc)
                self.mark_home_unknown()
        except SafeStop:
            # Calibration/startup can own motion while the passive graph is healthy.
            pass

    def _poll_camera(self, services, topics):
        n = self.node
        camera_service, camera_topics = discover_camera(services, topics)
        for key, actual in camera_topics.items():
            self._unique_topic(topics, actual, CAMERA_TOPICS[key][1], required=key != 'depth')
        rgb_topic = n.resolve_topic_name(n.camera_raw_topic)
        if camera_topics['rgb'] != rgb_topic:
            raise SafeStop(f'Discovered {camera_topics["rgb"]}; RGB pipeline is bound to {rgb_topic}')
        if camera_topics['info'] != n.resolve_topic_name(n.camera_info_topic):
            raise SafeStop(f'CameraInfo subscription does not match {camera_topics["info"]}')
        self._unique_topic(topics, '/dobot_vision/auto_center_rgb', 'std_msgs/msg/String')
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
        return camera_service, camera_topics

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
        for label, sample in (('Dobot hardware identity', self.robot_identity),
                              ('Orbbec device info', self.camera_info),
                              ('validator parameters', self.validated_params),
                              ('firmware HOME configuration', self.home_settings)):
            if sample is None or not 0 <= now - sample[0] <= 5.:
                raise SafeStop(f'Waiting for fresh {label}')
        robot = self.robot_identity[1]
        camera = self.camera_info[1]
        settings = self.validated_params[1]
        if not robot.get('serial') or not robot.get('firmware') or not camera.get('firmware'):
            raise SafeStop('Waiting for robot and Orbbec serial/firmware')
        if (settings.get('enable_collision_check') is not True
                or settings.get('detect_ground_collision') is not True
                or any(not settings.get(axis) or len(settings[axis]) != 2
                       or not np.isfinite(settings[axis]).all()
                       or not settings[axis][0] < settings[axis][1] for axis in AXES)
                or any(type(settings.get(key)) not in (int, float) or not np.isfinite(settings[key])
                       or settings[key] <= 0 for key in ('collision_step_mm', 'collision_joint_step_deg'))):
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
        n = self.node
        with n._frame_condition:
            intrinsics = n._latest_camera_intrinsics
            info_stamp = n._latest_camera_intrinsics_time
        if (intrinsics is None or info_stamp is None or not 0 <= now - info_stamp <= 2.
                or [intrinsics['image_width'], intrinsics['image_height']] != [width, height]
                or intrinsics['frame_id'] != packet['rgb_frame_id']):
            raise SafeStop('Waiting for fresh Orbbec CameraInfo matching the live RGB resolution and optical frame')
        guard = n._safety().config
        workspace = asdict(guard) if guard.allow_real_motion else None
        return {'robot': {key: robot[key] for key in ('serial', 'firmware')},
                'camera': dict(camera, namespace=namespace, resolution=[width, height],
                               frame=packet['rgb_frame_id'], intrinsics=intrinsics),
                'tool': os.environ.get('MAGICIAN_TOOL', ''),
                'rail': os.environ.get('MAGICIAN_RAIL_IN_USE', 'false'),
                'workspace_guard': workspace, 'joint_limits': settings,
                'ptp': self.interfaces['ptp'], 'firmware_home': list(self.home_settings[1] or []),
                'application_limits': fingerprint(asdict(self.base_config)),
                'interlock_topic': n.hardware_interlock_topic}

    def workspace_contains(self, pose):
        # A separately approved guard may further constrain Auto Center.
        # The station's measured envelope is enforced by check_geometry.
        guard = self.node._safety().config
        return not getattr(self.node, 'workspace_guard_error', '') and (
            not guard.allow_real_motion or guard.workspace.contains(pose))

    def observe_operator_home(self, payload):
        """Watch an independently authorized physical HOME without sending a command."""
        n = self.node
        if payload.get('operator_home') is not True:
            raise ValueError('Confirm you will execute the approved physical HOME procedure')
        if not n._motion_admission_lock.acquire(blocking=False):
            raise SafeStop('Wait for the pending operation before observing HOME')
        try:
            self.check_motion_interfaces()
            self.check_interlock()
            generation = self.servo.stop_generation
            before, _ = self.servo.robot(centering=True, require_home=False, require_workspace=False)
            self.mark_home_unknown()
            if np.max(np.abs(before - self.firmware_home_pose())) <= .2:
                raise SafeStop('Start HOME observation off the configured endpoint using the approved station procedure')
            if not self.verify_observed_home(generation, before, guarded=True):
                raise SafeStop('HOME was not observed at rest; check TCP, alarms, interlock and the configured endpoint')
            with n._control_lock:
                if generation != self.servo.stop_generation:
                    raise SafeStop('STOP arrived during HOME observation')
                with n._goal_lock:
                    n._homing_confirmed = True
            return {'homed': True}
        finally:
            n._motion_admission_lock.release()

    def check_interlock(self):
        if not getattr(self.node, 'auto_center_only', False):
            return
        topic = self.node.hardware_interlock_topic
        if not topic:
            return  # Physical circuit is verified by the operator at commissioning and start.
        actual = self.node.resolve_topic_name(topic)
        self._unique_topic(dict(self.node.get_topic_names_and_types()), actual, 'std_msgs/msg/Bool')
        status = self.node.hardware_interlock_sample
        if (status is None or status[0] is not True
                or not 0 <= time.monotonic() - status[1] <= self.base_config.feedback_timeout_sec):
            raise CenterStop('FAULT', f'Hardware interlock {actual} is open or its feedback is stale')

    def start(self):
        if self.servo.active or self.node._operation_is_active():
            raise SafeStop('Wait for active motion to finish before rechecking the station')
        if self.binding is not None and self.node._control_snapshot()['state'] != 'FAULT':
            self.servo.robot(centering=True, require_home=False, require_workspace=False)
            self.session_fault = ''
        return self.status()

    def verify_observed_home(self, stop_generation, before, *, guarded=False):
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
                if guarded:
                    self.check_interlock()
                    if self.session_fault or not np.array_equal(target, self.firmware_home_pose()):
                        return False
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
            except SafeStop:
                return False
            time.sleep(.03)
        return False

    def status(self):
        profile = self.profile.load()
        readiness = {'HARDWARE_READY': False, 'CAMERA_READY': False, 'STATION_READY': False,
                     'MOTION_READY': False, 'TARGET_READY': False, 'AUTO_CENTER_READY': False}
        blocker = ''
        state = ''
        hint = 'Check Dobot power, USB serial, alarm state and live TCP/joint feedback on the Jetson.'
        startup_errors = {key: value for key in ('dobot', 'orbbec')
                          if (value := os.environ.get(f'DOBOT_{key.upper()}_STARTUP_ERROR'))}
        try:
            if startup_errors:
                hint = 'After correcting the device connection, restart dobot-magician.service on the Jetson.'
                raise SafeStop(' '.join(startup_errors.values()))
            tcp, _ = self.servo.robot(
                centering=True, require_home=False, require_workspace=False,
                allow_motion=self.servo.active)
            readiness['HARDWARE_READY'] = True
            missing = self.missing_motion_interfaces()
            hint = 'Check Orbbec USB and the live RGB detection stream.'
            packet = self.servo.packet(centering=True)
            graph_ready = self.binding is not None and 0 <= time.monotonic() - self.graph_stamp <= 2.
            readiness['CAMERA_READY'] = graph_ready
            if missing:
                hint = 'Run the Host runtime inspection and restore the listed ROS interfaces.'
                raise SafeStop('ROS motion interfaces unavailable: ' + ', '.join(missing))
            hint = 'Restore the ROS interface or live device data listed in the discovery blocker.'
            if not graph_ready:
                raise SafeStop(self.discovery_error or 'ROS interface discovery expired')
            hint = 'Check the physical interlock and restore its live safety feedback if configured.'
            self.check_interlock()
            hint = 'Restore the approved workspace guard specified at deployment.'
            if getattr(self.node, 'workspace_guard_error', ''):
                raise SafeStop(self.node.workspace_guard_error)
            if not (getattr(self.node, 'auto_center_only', False) or self.node._safety().config.allow_real_motion):
                raise SafeStop('The existing workspace guard does not authorize real motion')
            readiness['MOTION_READY'] = True
            hint = 'Open Guided Commissioning and review the detected station and saved profile.'
            _, config, poses = self.resolve_profile()
            readiness['STATION_READY'] = True
            hint = 'Show a distinct object in fresh RGB and verify its registered depth if required.'
            self.servo.target_candidates(packet, config, require_safe_depth=True)
            readiness['TARGET_READY'] = True
            hint = 'Wait for motion to end. After a fault, inspect the station and use Recheck Station.'
            self.check_motion_interfaces(missing)
            if self.node._motion_admission_lock.locked():
                raise SafeStop('Wait for the pending manual motion or HOME request')
            hint = 'Complete operator HOME and use the approved path to the commissioned observation range.'
            self.check_center_position(tcp, config, poses)
            readiness['AUTO_CENTER_READY'] = True
        except (SafeStop, ValueError, TypeError, KeyError, ConnectionError) as exc:
            blocker = str(exc)
            state = getattr(exc, 'state', '')
            if state == 'CAMERA_TIMEOUT':
                hint = 'Restore fresh Orbbec RGB and registered depth as required by the station profile.'
        if self.session_fault or self.node._control_snapshot()['state'] == 'FAULT':
            state = 'FAULT'
        elif state != 'COMMISSIONING_REQUIRED':
            state = next((name for name in reversed(readiness) if readiness[name]), 'CHECK_HARDWARE')
        now = time.monotonic()
        n = self.node
        with n._frame_condition:
            info_stamp = n._latest_camera_intrinsics_time
            intrinsics = n._latest_camera_intrinsics if info_stamp is not None and 0 <= now - info_stamp <= 2. else None
        return {'state': state, 'checks': readiness, 'blocker': blocker,
                'blocker_hint': hint if blocker else '',
                'recheck_required': bool(self.session_fault),
                'interfaces': self.interfaces, 'binding': self.binding,
                'discovery_error': self.discovery_error,
                'hardware_startup': startup_errors,
                'auto_center_only': getattr(n, 'auto_center_only', False),
                'firmware_home': self.fresh_discovery_value(self.home_settings, now),
                'detected_robot': self.fresh_discovery_value(self.robot_identity, now),
                'detected_camera': self.fresh_discovery_value(self.camera_info, now),
                'camera_intrinsics': intrinsics,
                'profile_status': profile.get('status') if profile else 'MISSING',
                'verification_utc': profile.get('verified_utc') if profile else None,
                'observation_poses': profile.get('observation_poses', []) if profile else [],
                'homed': self.node._homing_confirmed}

    @staticmethod
    def fresh_discovery_value(sample, now):
        return sample[1] if sample is not None and 0 <= now - sample[0] <= 5. else None

    def missing_motion_interfaces(self):
        waitables = {
            '/PTP_action': self.node.ptp_action.server_is_ready,
            '/dobot_visual_servo_validation_service': self.servo.validator.service_is_ready,
            '/dobot_observation_validation_service': self.observation_validator.service_is_ready,
        }
        return [name for name, ready in waitables.items() if not ready()]

    def check_motion_interfaces(self, missing=None):
        if self.session_fault:
            raise SafeStop(self.session_fault)
        control = self.node._control_snapshot()['state']
        if control != 'IDLE' or self.node._operation_is_active():
            raise SafeStop(f'Robot control is {control}; resolve faults or wait for the active operation')
        missing = self.missing_motion_interfaces() if missing is None else missing
        if missing:
            raise SafeStop('ROS motion interfaces unavailable: ' + ', '.join(missing))

    def check_center_position(self, tcp, config, poses):
        if not self.node._homing_confirmed:
            raise SafeStop('Complete the station HOME procedure and verify its endpoint before Auto Center')
        if not (getattr(self.node, 'auto_center_only', False) or self.node._safety().config.allow_real_motion):
            raise SafeStop('Workspace safety config does not authorize real motion')
        reserve = np.array([config.center_stop_margin_mm, config.center_stop_margin_mm, 0., 0.])
        if not all(self.workspace_contains(point) for point in (tcp - reserve, tcp + reserve)):
            raise SafeStop('Current TCP is outside the workspace with the measured stop margin')
        config.check_geometry(tcp, tcp, centering=True)
        if not any(np.max(np.abs(pose[2:] - tcp[2:])) <= POSE_TOLERANCE
                   and np.linalg.norm(pose[:2] - tcp[:2]) <= config.max_travel_mm for pose in poses):
            raise SafeStop('Use the approved operator path to an observation height and range')

    def resolve_profile(self):
        binding = self.binding
        if binding is None or time.monotonic() - self.graph_stamp > 2.:
            raise CenterStop('CHECK_HARDWARE', self.discovery_error or 'ROS graph lease expired')
        profile = self.profile.load()
        if not profile:
            raise CenterStop('COMMISSIONING_REQUIRED', self.profile.error)
        if profile['status'] != 'VERIFIED':
            raise CenterStop('COMMISSIONING_REQUIRED', 'Station profile was invalidated after a physical change')
        if getattr(self.node, 'auto_center_only', False) and profile.get('interlock_verified') is not True:
            raise CenterStop('COMMISSIONING_REQUIRED', 'Complete Guided Commissioning with physical interlock verification')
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
        if self.binding is None or time.monotonic() - self.graph_stamp > 2.:
            raise SafeStop(self.discovery_error or 'ROS graph lease expired before commissioning')
        binding = self.binding
        if binding['tool'] != 'suction_cup' or binding['rail'] != 'false':
            raise SafeStop('Verify the suction-cup model and fixed base')
        self.check_interlock()
        if getattr(n, 'workspace_guard_error', ''):
            raise SafeStop(n.workspace_guard_error)
        if not (getattr(n, 'auto_center_only', False) or binding['workspace_guard']):
            raise SafeStop('The existing workspace guard does not authorize real motion')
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
                clearance = config.stop_depth_mm + config.max_step_mm + config.center_stop_margin_mm
                if np.isfinite(value[0][2]) and value[0][2] > clearance:
                    break
            else:
                raise SafeStop('No registered test-target depth with enough clearance')
        config.check_geometry(pose, pose, centering=True)
        probes = []
        reserve = np.r_[config.center_stop_margin_mm * np.ones(2), 0., 0.]
        if not all(self.workspace_contains(point) for point in (pose - reserve, pose + reserve)):
            raise SafeStop('Measured observation pose has insufficient workspace stopping margin')
        for axis in np.eye(2):
            rejections = []
            for sign in (1., -1.):
                target = pose + np.r_[axis * sign * config.initial_probe_mm, 0., 0.]
                if not all(self.workspace_contains(point) for point in (target - reserve, target + reserve)):
                    rejections.append('Probe leaves the approved workspace')
                    continue
                try:
                    config.check_geometry(pose, target, centering=True)
                except SafeStop as exc:
                    rejections.append(str(exc))
                    continue
                request = EvaluatePTPTrajectory.Request(target=target.tolist(), motion_type=2)
                reply = n._wait_for_future(self.servo.validator.call_async(request), 2.)
                if reply.is_valid:
                    probes.append(target.tolist())
                    break
                rejections.append(reply.message)
            else:
                label = 'X' if axis[0] else 'Y'
                raise SafeStop(f'{label} probe rejected: ' + ' / '.join(dict.fromkeys(rejections)))
        latest, _ = self.servo.robot(centering=True, require_home=False, require_workspace=False)
        if (np.max(np.abs(latest - pose)) > .1 or self.binding != binding
                or time.monotonic() - self.graph_stamp > 2.):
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
        origin, first = self.servo.robot(centering=True, require_home=False, require_workspace=False)
        last, count = first, 1
        deadline = time.monotonic() + config.center_stop_settle_sec + config.feedback_timeout_sec
        while time.monotonic() < deadline:
            pose, sample = self.servo.robot(centering=True, require_home=False, require_workspace=False)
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
        saving = payload.get('save') is True
        required = ('workspace_verified', 'stop_verified', 'mount_verified', 'observation_verified')
        if saving and any(payload.get(key) is not True for key in required):
            raise ValueError('Verify physical workspace, mount, STOP/E-STOP and observation before saving')
        if saving and getattr(self.node, 'auto_center_only', False) and payload.get('interlock_verified') is not True:
            raise ValueError('Verify the physical hardware interlock before saving')
        result = self.plan(payload)
        if getattr(self.node, 'auto_center_only', False):
            result['interlock_verified'] = saving
        review_key = fingerprint({key: result[key] for key in ('binding_sha256', 'motion', 'evidence')})
        pose = result['observation_poses'][0]
        if not saving:
            token = secrets.token_urlsafe(24)
            with self.profile.lock:
                if generation != self.profile_generation:
                    raise SafeStop('Station changed during commissioning. Run the plan check again')
                self.commissioning_review = (token, review_key, finite_pose(pose), time.monotonic(),
                                             result['reference_pose'] is not None)
            return {'poses': result['observation_poses'], 'probes': result['probes'],
                    'joint_limits': result['binding']['joint_limits'],
                    'review_token': token,
                    'tests': ['Survey full-arm and assembly clearance', 'Measure software STOP and settling',
                              'Test physical E-STOP', 'Check fixed-Z RGB-only clearance if requested']}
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
            review = self.commissioning_review
            if (review is None or payload.get('review_token') != review[0] or review_key != review[1]
                    or np.max(np.abs(finite_pose(pose) - review[2])) > .1
                    or time.monotonic() - review[3] > 900
                    or (payload.get('reference_verified') is True) != review[4]):
                raise SafeStop('Plan expired or the pose or inputs changed. Run the plan check again')
            self.profile.save(result)
            self.commissioning_review = None
        return {'saved': True, 'poses': result['observation_poses']}

    def invalidate(self):
        if self.servo.active:
            self.servo.stop(reason='Station profile invalidated after a physical change')
        with self.profile.lock:
            self.profile_generation += 1
            self.commissioning_review = None
            profile = self.profile.load()
            if profile:
                self.profile.save(dict(profile, status='INVALIDATED'))
        return {'invalidated': True}
