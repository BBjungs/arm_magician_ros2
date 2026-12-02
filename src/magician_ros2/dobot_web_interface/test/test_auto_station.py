from dataclasses import asdict
from types import SimpleNamespace
from unittest.mock import Mock
import time

import pytest

from dobot_vision_yolo.visual_servo_controller import SafeStop, ServoConfig
from dobot_web_interface.auto_station import (
    AutoStation, PROFILE_FIELDS, StationProfile, discover_camera, fingerprint,
)


def test_camera_discovery_uses_the_orbbec_service_namespace():
    services = [('/lab/vision/get_device_info', ['orbbec_camera_msgs/srv/GetDeviceInfo'])]
    topics = {'/lab/vision/color/image_raw': ['sensor_msgs/msg/Image'],
              '/lab/vision/color/camera_info': ['sensor_msgs/msg/CameraInfo']}
    service, discovered = discover_camera(services, topics)
    assert service == services[0][0]
    assert discovered['rgb'] == '/lab/vision/color/image_raw'
    with pytest.raises(SafeStop, match='Expected one Orbbec'):
        discover_camera(services + [('/other/get_device_info', services[0][1])], topics)
    with pytest.raises(SafeStop, match='Missing Orbbec'):
        discover_camera(services, {})


def station(tmp_path):
    node = SimpleNamespace(create_client=Mock(return_value=Mock()),
                           camera_health_runtime_status=lambda: {'streams': {'depth': {'fresh': True}}})
    servo = SimpleNamespace(config=ServoConfig())
    manager = AutoStation(node, servo, tmp_path / 'station_profile.yaml')
    manager.binding = {'robot': {'serial': 'R1'}, 'camera': {'serial': 'C1', 'resolution': [640, 480]}}
    manager.graph_stamp = time.monotonic()
    data = asdict(servo.config)
    data.update(free_volume_min_mm=[100., -150., 0.], free_volume_max_mm=[400., 150., 400.],
                assembly_radius_mm=20., center_stop_margin_mm=2., center_stop_settle_sec=.2)
    profile = dict(version=1, status='VERIFIED', evidence='operator trial',
                   binding_sha256=fingerprint(manager.binding),
                   motion={key: data[key] for key in PROFILE_FIELDS},
                   observation_poses=[[200., 0., 130., 0.]])
    return manager, profile


def test_profile_is_saved_and_reused_then_rejects_changed_camera(tmp_path):
    manager, data = station(tmp_path)
    manager.profile.save(data)
    reopened = StationProfile(manager.profile.path)
    assert reopened.load() == data
    assert manager.resolve_profile()[2][0].tolist() == [200., 0., 130., 0.]
    manager.binding['camera']['serial'] = 'other'
    with pytest.raises(SafeStop, match='differs'):
        manager.resolve_profile()


def test_invalidated_or_missing_profile_never_authorizes_motion(tmp_path):
    manager, data = station(tmp_path)
    with pytest.raises(SafeStop, match='Commission'):
        manager.resolve_profile()
    manager.profile.save(dict(data, status='INVALIDATED'))
    with pytest.raises(SafeStop, match='invalidated'):
        manager.resolve_profile()


def test_depth_loss_requires_an_approved_fixed_z_workspace(tmp_path):
    manager, data = station(tmp_path)
    manager.node.camera_health_runtime_status = lambda: {'streams': {}}
    manager.profile.save(data)
    with pytest.raises(SafeStop, match='Fresh depth'):
        manager.resolve_profile()
    data['motion']['center_allow_rgb_only'] = True
    manager.profile.save(data)
    assert manager.resolve_profile()[1].center_allow_rgb_only


def test_ambiguous_publisher_is_rejected_before_hardware_admission(tmp_path):
    manager, _ = station(tmp_path)
    endpoints = [SimpleNamespace(node_name=str(i), node_namespace='/',
                                 topic_type='std_msgs/msg/String') for i in range(2)]
    manager.node.get_publishers_info_by_topic = lambda _: endpoints
    with pytest.raises(SafeStop, match='Ambiguous publishers'):
        manager._unique_topic({'/topic': ['std_msgs/msg/String']}, '/topic', 'std_msgs/msg/String')


def test_start_system_is_read_only(tmp_path):
    manager, _ = station(tmp_path)
    manager.node._operation_is_active = lambda: False
    manager.node._control_snapshot = lambda: {'state': 'IDLE'}
    manager.node.ptp_action = Mock()
    manager.servo.active = False
    manager.servo.robot = Mock(return_value=([200., 0., 130., 0.], 1.))
    manager.status = Mock(return_value={'state': 'STATION_READY'})
    assert manager.start()['state'] == 'STATION_READY'
    manager.servo.robot.assert_called_once()
    manager.node.ptp_action.send_goal_async.assert_not_called()
