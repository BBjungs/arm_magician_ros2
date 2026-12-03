from concurrent.futures import Future
from dataclasses import asdict, replace
import json
from types import MethodType, SimpleNamespace
from unittest.mock import Mock
import threading
import time

import numpy as np
import pytest
import yaml

from dobot_vision_yolo.visual_servo_controller import SafeStop, ServoConfig, TargetTracker
from dobot_web_interface.auto_station import AutoStation
from dobot_web_interface.visual_servo_runtime import VisualServoRuntime
from dobot_web_interface.web_interface import DobotWebNode


def detection(stamp=10., depth=250.):
    return dict(rgb_stamp=stamp, depth_stamp=stamp, registered_depth=True,
                rgb_frame_id='rgb_optical', depth_frame_id='depth_optical', image_size=[640, 480],
                detections=[dict(class_name='black_cap', depth_valid=True, depth_mm=depth,
                    center_pixel=[320., 240.], bbox=[300., 220., 340., 260.], confidence=.95)])


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    monkeypatch.setenv('MAGICIAN_TOOL', 'suction_cup')
    n = SimpleNamespace(_goal_lock=threading.RLock(), _integration_lock=threading.RLock(),
        _control_lock=threading.RLock(), _vision_lock=threading.RLock(),
        _motion_admission_lock=threading.Lock(), _frame_condition=threading.Condition(),
        _latest_camera_intrinsics=None, _latest_camera_intrinsics_time=None,
        _latest_tcp_pose=[220., 0., 160., 0.], _latest_joints_deg=[0., 30., 30., 0.],
        _latest_tcp_pose_time=time.monotonic(), _latest_joints_time=time.monotonic(),
        _active_goal_handle=None, _homing_confirmed=True, _alarm_codes=[],
        _alarm_time=time.monotonic(), _system_fault='', _startup_action_active=False,
        _control_state='IDLE', _control_owner='', _control_ticket=0, _control_stop_acknowledged=False,
        _vision_cancel_event=threading.Event(), _operator_cancel_event=threading.Event(),
        _vision_detections=detection(), _vision_detections_time=time.monotonic(),
        _calibration_status={'ready': False, 'state': 'FAIL'})
    for name in ('_control_snapshot', '_begin_control_operation', '_mark_control_running',
                 '_request_control_stop', '_acknowledge_control_stop', '_finish_control_operation',
                 '_fault_control_operation'):
        setattr(n, name, MethodType(getattr(DobotWebNode, name), n))
    n._operation_is_active = lambda: bool(n._control_owner)
    n._calibration_is_active = lambda: False
    n.get_clock = lambda: SimpleNamespace(now=lambda: SimpleNamespace(nanoseconds=10_000_000_000))
    n._safety = lambda: SimpleNamespace(config=SimpleNamespace(allow_real_motion=True,
        workspace=SimpleNamespace(contains=lambda pose: True)))
    n.create_client = Mock(return_value=Mock(service_is_ready=Mock(return_value=True)))
    n.ptp_action = Mock(server_is_ready=Mock(return_value=True))
    config = asdict(ServoConfig())
    config.update(geometry_confirmed=True, free_volume_min_mm=[100., -150., 0.],
                  free_volume_max_mm=[400., 150., 400.], assembly_radius_mm=20.)
    path = tmp_path / 'servo.yaml'
    path.write_text(yaml.safe_dump({'visual_servo': config}))
    return VisualServoRuntime(n, path)


CONFIRM = dict(workspace_clear=True, estop_tested=True, assembly_envelope_confirmed=True)


def test_explicit_enable_does_not_move_or_require_a_calibration_bundle(runtime):
    result = runtime.enable(CONFIRM)
    assert result['accepted'] and not result['motion_command_sent']
    runtime.node.ptp_action.send_goal_async.assert_not_called()
    assert runtime.node._calibration_status == {'ready': False, 'state': 'FAIL'}


@pytest.mark.parametrize('key', CONFIRM)
def test_enable_requires_each_operator_confirmation(runtime, key):
    with pytest.raises(ValueError):
        runtime.enable({**CONFIRM, key: False})
    runtime.node.ptp_action.send_goal_async.assert_not_called()


@pytest.mark.parametrize('attribute,value', [('_alarm_codes', [1]), ('_alarm_time', 0.),
    ('_latest_tcp_pose_time', 0.), ('_latest_joints_time', 0.), ('_latest_tcp_pose', [float('nan')]*4),
    ('_homing_confirmed', False), ('_system_fault', 'hardware failure'),
    ('_active_goal_handle', object()), ('_startup_action_active', True)])
def test_robot_gates_cannot_be_bypassed(runtime, attribute, value):
    setattr(runtime.node, attribute, value)
    with pytest.raises(SafeStop):
        runtime.enable(CONFIRM)
    runtime.node.ptp_action.send_goal_async.assert_not_called()


def test_workspace_permission_is_not_replaced_by_checkbox(runtime):
    runtime.node._safety = lambda: SimpleNamespace(config=SimpleNamespace(allow_real_motion=False))
    with pytest.raises(SafeStop, match='authorize'):
        runtime.enable(CONFIRM)


def test_stop_during_enable_cannot_create_a_new_permit(runtime):
    runtime.health = Mock(side_effect=lambda **kw: runtime.stop())
    with pytest.raises(SafeStop, match='during ENABLE'):
        runtime.enable(CONFIRM)
    assert runtime.enabled_until == 0


def test_stop_during_start_cannot_be_cleared(runtime):
    runtime.enable(CONFIRM)
    runtime.health = Mock(side_effect=lambda **kw: runtime.stop())
    with pytest.raises(SafeStop, match='during START'):
        runtime.start()
    assert runtime.worker is None
    runtime.node.ptp_action.send_goal_async.assert_not_called()


def prepare_motion(runtime):
    runtime.enable(CONFIRM)
    runtime.node._begin_control_operation('visual_servo')
    runtime.validated_start = np.array(runtime.node._latest_tcp_pose)
    runtime.validated_target = runtime.validated_start + [1., 0., 0., 0.]
    runtime.validated_at = time.monotonic()
    return runtime.validated_target.copy()


def test_late_goal_acceptance_after_timeout_is_cancelled_and_faulted(runtime):
    target = prepare_motion(runtime)
    future = Future()
    runtime.node.ptp_action.send_goal_async.return_value = future
    runtime.node._wait_for_future = Mock(side_effect=TimeoutError('send timeout'))
    with pytest.raises(TimeoutError):
        runtime.move(target, .1, .1)
    assert runtime.uncertain_motion
    handle = Mock(accepted=True)
    future.set_result(handle)
    handle.cancel_goal_async.assert_called()
    # Worker finalization latches uncertainty; no retry can obtain control.
    runtime.node._fault_control_operation()
    with pytest.raises(RuntimeError):
        runtime.start()


def test_stop_before_goal_response_cancels_accepted_motion(runtime):
    target = prepare_motion(runtime)
    response = Future()
    runtime.node.ptp_action.send_goal_async.return_value = response
    terminal = Future()
    terminal.set_result(SimpleNamespace(status=5))
    handle = Mock(accepted=True, get_result_async=Mock(return_value=terminal))
    def wait(*args):
        runtime.stop()
        response.set_result(handle)
        return handle
    runtime.node._wait_for_future = wait
    with pytest.raises(SafeStop):
        runtime.move(target, .1, .1)
    handle.cancel_goal_async.assert_called()
    assert not runtime.uncertain_motion


def test_motion_result_exception_retains_uncertainty(runtime):
    target = prepare_motion(runtime)
    terminal = Future()
    terminal.set_exception(RuntimeError('transport lost'))
    handle = Mock(accepted=True, get_result_async=Mock(return_value=terminal))
    response = Future()
    response.set_result(handle)
    runtime.node.ptp_action.send_goal_async.return_value = response
    runtime.node._wait_for_future = lambda *args: handle
    with pytest.raises(RuntimeError, match='transport lost'):
        runtime.move(target, .1, .1)
    assert runtime.uncertain_motion
    assert runtime.node._active_goal_handle is handle


def test_invalid_terminal_result_keeps_handle_for_cancellation(runtime):
    target = prepare_motion(runtime)
    terminal = Future()
    terminal.set_result(SimpleNamespace(status=2))
    handle = Mock(accepted=True, get_result_async=Mock(return_value=terminal))
    response = Future()
    response.set_result(handle)
    runtime.node.ptp_action.send_goal_async.return_value = response
    runtime.node._wait_for_future = lambda *args: handle
    with pytest.raises(SafeStop, match='not terminal'):
        runtime.move(target, .1, .1)
    assert runtime.uncertain_motion
    runtime.cancel()
    handle.cancel_goal_async.assert_called()


@pytest.mark.parametrize('change', ['expired', 'target', 'start', 'speed'])
def test_path_validation_is_bound_to_pose_target_time_and_speed(runtime, change):
    target = prepare_motion(runtime)
    velocity = .1
    if change == 'expired': runtime.validated_at -= 1
    if change == 'target': target[1] += 1
    if change == 'start': runtime.node._latest_tcp_pose[1] += 1
    if change == 'speed': velocity = .2
    with pytest.raises(SafeStop):
        runtime.move(target, velocity, .1)
    runtime.node.ptp_action.send_goal_async.assert_not_called()


def test_post_motion_median_uses_only_fresh_stationary_batch(runtime):
    samples = iter([detection(10.1, 250.), detection(10.2, 251.), detection(10.3, 250.5)])
    poses = iter([(np.array([220., 0., 160., 0.]), stamp) for stamp in (1., 2., 3.)])
    runtime.health = lambda **kw: next(poses)
    runtime.packet = lambda: next(samples)
    runtime.ros_now = lambda: 10.4
    runtime.tracker = TargetTracker(runtime.config)
    observation = runtime.observe(after_stamp=10.)
    assert observation.feature[2] == 250.5
    assert observation.rgb_stamp == observation.depth_stamp == 10.3


def test_moving_tcp_cannot_be_used_for_learning(runtime):
    samples = iter([detection(10.1), detection(10.2)])
    poses = iter([(np.array([220., 0., 160., 0.]), 1.), (np.array([221., 0., 160., 0.]), 2.)])
    runtime.health = lambda **kw: next(poses)
    runtime.packet = lambda: next(samples)
    runtime.ros_now = lambda: 10.4
    with pytest.raises(SafeStop, match='not stationary'):
        runtime.observe(after_stamp=10.)


def test_shutdown_cancels_and_waits_for_worker_before_ros_teardown(runtime):
    runtime.worker = Mock(is_alive=Mock(return_value=True))
    runtime.node._active_goal_handle = Mock()
    runtime.shutdown()
    runtime.node._active_goal_handle.cancel_goal_async.assert_called()
    runtime.worker.join.assert_called_once()
    assert runtime.uncertain_motion
    assert runtime.node._control_snapshot()['state'] == 'FAULT'


def configure_center(runtime, *, allow_rgb_only=True):
    runtime.config = replace(runtime.config, center_commissioned=True,
                             center_evidence='test fixture',
                             center_observation_pose_mm=runtime.node._latest_tcp_pose.copy(),
                             center_allow_rgb_only=allow_rgb_only,
                             center_stop_margin_mm=1., center_stop_settle_sec=.1)
    runtime.node.tcp_pose_topic = 'dobot_pose_raw'
    runtime.node._latest_tcp_pose_source = runtime.node.tcp_pose_topic
    runtime.stamped_xyz = (np.array(runtime.node._latest_tcp_pose[:3]), 10., 'magician_base_link')
    runtime.joint_stamp = 10.
    runtime.node.get_parameter = lambda _: SimpleNamespace(value=False)
    runtime.center_packet = dict(rgb_stamp=10., rgb_frame_id='rgb_optical',
                                 image_size=[640, 480], detections=detection()['detections'])
    runtime.center_frames.append(runtime.center_packet)
    runtime.center_received = time.monotonic()

    def no_depth(*args, **kwargs):
        return runtime.center_packet
    runtime._with_depth = no_depth
    return dict(CONFIRM, point=[320, 240], rgb_stamp=10.)


def test_center_admission_uses_rgb_without_depth_after_commissioning(runtime, monkeypatch):
    payload = configure_center(runtime)
    thread = Mock()
    monkeypatch.setattr('dobot_web_interface.visual_servo_runtime.threading.Thread', Mock(return_value=thread))
    assert runtime.start_center(payload)['accepted']
    assert runtime.centering
    thread.start.assert_called_once()
    runtime.node.ptp_action.send_goal_async.assert_not_called()


def test_center_depth_unavailable_without_rgb_only_authorization(runtime):
    payload = configure_center(runtime, allow_rgb_only=False)
    with pytest.raises(SafeStop, match='registered target depth'):
        runtime.start_center(payload)
    runtime.node.ptp_action.send_goal_async.assert_not_called()


def test_center_commissioning_does_not_authorize_legacy_z_approach(runtime):
    configure_center(runtime)
    with pytest.raises(SafeStop, match='XY Auto Center only'):
        runtime.enable(CONFIRM)


def test_center_refuses_simulation_clock(runtime):
    payload = configure_center(runtime)
    runtime.node.get_parameter = lambda _: SimpleNamespace(value=True)
    with pytest.raises(SafeStop, match='hardware clock'):
        runtime.start_center(payload)
    runtime.node.ptp_action.send_goal_async.assert_not_called()


def configure_station(runtime, tmp_path):
    payload = configure_center(runtime)
    runtime.center_packet['preview_jpeg'] = 'preview'
    station = AutoStation(runtime.node, runtime, tmp_path / 'station.yaml')
    station.binding, station.graph_stamp = {}, time.monotonic()
    station.resolve_profile = Mock(return_value=(
        {'status': 'VERIFIED'}, runtime.config, [np.array(runtime.node._latest_tcp_pose)]))
    runtime.station = station
    return dict(payload, motion_authorized=True)


@pytest.mark.parametrize('block', ['PTP', 'observation', 'HOME', 'workspace', 'target', 'depth', 'stale'])
def test_station_status_and_start_report_the_same_guard(runtime, tmp_path, block):
    payload = configure_station(runtime, tmp_path)
    runtime.station.observation_validator = Mock(service_is_ready=Mock(return_value=True))
    assert runtime.center_status()['station']['checks']['AUTO_CENTER_READY']
    if block == 'PTP':
        runtime.node.ptp_action.server_is_ready.return_value = False
    if block == 'observation':
        runtime.station.observation_validator.service_is_ready.return_value = False
    if block == 'HOME':
        runtime.node._homing_confirmed = False
    if block == 'workspace':
        runtime.node._safety = lambda: SimpleNamespace(config=SimpleNamespace(allow_real_motion=False))
    if block == 'target':
        runtime.center_packet['detections'] = []
    if block == 'depth':
        profile, config, poses = runtime.station.resolve_profile()
        runtime.station.resolve_profile.return_value = (
            profile, replace(config, center_allow_rgb_only=False), poses)
        runtime.center_packet['registered_depth'] = False
    if block == 'stale':
        runtime.center_packet['rgb_stamp'] = 1.
    status = runtime.center_status()
    assert not status['station']['checks']['AUTO_CENTER_READY']
    assert status['blocker']
    if block == 'stale':
        assert 'preview_jpeg' not in status
    with pytest.raises(SafeStop):
        runtime.start_center(payload)
    runtime.node.ptp_action.send_goal_async.assert_not_called()


def test_station_locks_selected_object_before_any_motion(runtime, tmp_path, monkeypatch):
    payload = configure_station(runtime, tmp_path)
    runtime.center_packet['detections'].append({
        **runtime.center_packet['detections'][0], 'bbox': [380., 220., 420., 260.],
        'center_pixel': [400., 240.],
    })
    worker = Mock()
    monkeypatch.setattr(runtime, '_start_worker', worker)
    with pytest.raises(SafeStop, match='ambiguous'):
        runtime.start_center({'motion_authorized': True})
    worker.assert_not_called()
    old = runtime.center_packet
    moved = {**old['detections'][0], 'bbox': [306., 221., 347., 261.],
             'center_pixel': [326., 241.]}
    runtime.center_packet = dict(old, rgb_stamp=10.1, detections=[moved, old['detections'][1]])
    monkeypatch.setattr(runtime, 'ros_now', lambda: 10.1)
    assert runtime.start_center(payload)['accepted']
    tracker = worker.call_args.args[1]
    np.testing.assert_array_equal(tracker.previous[0], [326., 241.])
    runtime.node.ptp_action.send_goal_async.assert_not_called()


@pytest.mark.parametrize('failure', ['raw', 'stamped', 'alarm', 'camera', 'validator'])
def test_center_disconnected_or_stale_feedback_blocks_admission(runtime, failure):
    payload = configure_center(runtime)
    if failure == 'raw':
        runtime.node._latest_tcp_pose_time = 0.
    if failure == 'stamped':
        runtime.stamped_xyz = None
    if failure == 'alarm':
        runtime.node._alarm_codes = [3]
    if failure == 'camera':
        runtime.center_received = 0.
    if failure == 'validator':
        runtime.validator.service_is_ready.return_value = False
    with pytest.raises(SafeStop):
        runtime.start_center(payload)
    runtime.node.ptp_action.send_goal_async.assert_not_called()


@pytest.mark.parametrize('outcome', ['success', 'tcp_mismatch', 'rejected', 'timeout', 'target_lost', 'stop'])
def test_center_action_results_and_stop(runtime, outcome):
    from dobot_vision_yolo.auto_center import AutoCenter, CenterStop
    target = prepare_motion(runtime)
    configure_center(runtime)
    runtime.centering = True
    runtime.run_id = 'test-run'
    logger = Mock()
    runtime.node.get_logger = lambda: logger
    runtime.controller = AutoCenter(runtime.config, runtime)
    runtime.controller.anchor = runtime.validated_start.copy()
    runtime.tracker = TargetTracker(runtime.config, centering=True)
    runtime.config = replace(runtime.config, motion_timeout_sec=.06)
    def settle(**kwargs):
        if outcome == 'success':
            runtime.node._latest_tcp_pose = target.tolist()
            runtime.stamped_xyz = (target[:3], 10., 'magician_base_link')
        return 10.25

    settled = Mock(side_effect=settle)
    runtime.wait_settled = settled
    terminal = Future()
    if outcome in ('success', 'tcp_mismatch'):
        terminal.set_result(SimpleNamespace(status=4, result=SimpleNamespace(achieved_pose=target)))
    handle = Mock(accepted=outcome != 'rejected', get_result_async=Mock(return_value=terminal))
    response = Future()
    response.set_result(handle)
    runtime.node.ptp_action.send_goal_async.return_value = response
    runtime.node._wait_for_future = lambda *_: handle

    def cancel():
        if outcome != 'timeout' and not terminal.done():
            terminal.set_result(SimpleNamespace(status=5))
    handle.cancel_goal_async.side_effect = cancel

    health = runtime.health

    def health_during_motion(*, allow_motion=False):
        if allow_motion and outcome == 'target_lost':
            raise CenterStop('TARGET_LOST', 'Target lost mid-move')
        if allow_motion and outcome == 'stop':
            runtime.stop()
        return health(allow_motion=allow_motion)

    runtime.health = health_during_motion
    if outcome == 'success':
        assert runtime.move(target, .1, .1) == 10.25
        goal = runtime.node.ptp_action.send_goal_async.call_args.args[0]
        assert goal.motion_type == 2
        assert list(goal.target_pose) == target.tolist()
        assert goal.velocity_ratio == goal.acceleration_ratio == .1
        settled.assert_called_once_with(after_result=True, stopping=False)
        events = [json.loads(call.args[0].split('] ', 1)[1])
                  for call in logger.info.call_args_list]
        assert [event['event'] for event in events] == ['ptp_goal_submitted', 'ptp_result']
        assert events[0]['run_id'] == 'test-run'
        assert events[0]['target_pose_mm_deg'] == target.tolist()
        assert events[1]['action_status'] == 4
    elif outcome == 'tcp_mismatch':
        with pytest.raises(SafeStop, match='Measured TCP did not reach'):
            runtime.move(target, .1, .1)
    else:
        with pytest.raises(SafeStop):
            runtime.move(target, .1, .1)
    assert runtime.uncertain_motion == (outcome == 'timeout')
    if outcome in ('target_lost', 'stop'):
        handle.cancel_goal_async.assert_called()
        settled.assert_called_once_with(after_result=True, stopping=True)


@pytest.mark.parametrize('confirmation', ['workspace_clear', 'estop_ready', 'interlock_ready'])
def test_inspection_requires_fresh_operator_motion_confirmation(runtime, tmp_path, confirmation):
    payload = configure_station(runtime, tmp_path)
    runtime.node.auto_center_only = True
    payload.update(workspace_clear=True, estop_ready=True, interlock_ready=True)
    del payload[confirmation]
    with pytest.raises(ValueError, match='E-STOP'):
        runtime.start_center(payload)
    runtime.station.resolve_profile.assert_not_called()
    runtime.node.ptp_action.send_goal_async.assert_not_called()
