import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from action_msgs.msg import GoalStatus
from rcl_interfaces.msg import ParameterType, ParameterValue

from dobot_web_interface.web_interface import DobotWebNode
from dobot_web_interface.web_interface import create_app
from dobot_web_interface.web_interface import operator_detection_counts


def _node_for_operator_status():
    """Build only the small, ROS-free surface used by operator_status."""
    node = object.__new__(DobotWebNode)
    node.vision_mode = 'fixed_camera'
    node._operator_job_lock = threading.RLock()
    node._operator_cancel_event = threading.Event()
    node._vision_cancel_event = threading.Event()
    node._control_lock = threading.RLock()
    node._control_state = 'IDLE'
    node._control_owner = ''
    node._control_ticket = 0
    node._control_stop_acknowledged = False
    node._operator_job = {
        'active': False,
        'state': 'IDLE',
        'message': 'รอคำสั่ง',
        'job': '',
        'place_id': '',
        'completed': 0,
        'total': 0,
        'failed': 0,
    }
    node._operator_places = lambda: [
        {'id': 'Zone A', 'label': 'โซน A'},
        {'id': 'Zone B', 'label': 'โซน B'},
    ]
    node.status = lambda: {
        'motion': {'active_goal': False, 'vision_sequence_active': False},
        'ros': {'ptp_action_ready': True, 'suction_ready': True,
                'alarm_state_fresh': True, 'no_critical_alarm': True, 'alarm_codes': []},
    }
    node.vision_status = lambda: {
        'depth_stream_ok': True,
        'depth_data_valid': True,
    }
    node.vision_detections = lambda: {
        'detections': [
            {'class_name': 'black_cap'},
            {'class_name': 'black_cap'},
            {'class_name': 'white_cap'},
            {'class_name': 'yellow_cap'},
            {'class_name': 'unrelated', 'center_pixel': [9, 8]},
        ]
    }
    node._select_target_preview_source = lambda request: {
        'selected': True,
        'class_name': request['object_class'],
        'place_id': request['place_id'],
        'pick_pose': [200, 0, 0, 0],
        'center_pixel': [10, 20],
    }
    node._safety_report = lambda payload: {
        'allowed': True,
        'checks': [
            {'name': name, 'ok': True}
            for name in ('camera', 'yolo', 'calibration', 'place', 'workspace')
        ],
    }
    node._safety = lambda: type(
        'Safety', (), {'config': type('Config', (), {'allow_real_motion': True})()}
    )()
    return node


def test_operator_counts_only_known_operator_classes():
    assert operator_detection_counts([
        {'class_name': 'black_cap'},
        {'class_name': 'black_cap'},
        {'class_name': 'white_cap'},
        {'class_name': 'yellow_cap'},
        {'class_name': 'blue_cap'},
        {},
    ]) == {'black': 2, 'white': 1, 'yellow': 1}


def test_operator_status_is_sanitized_and_thai_ready():
    status = DobotWebNode.operator_status(
        _node_for_operator_status(), {'job': 'black', 'place_id': 'Zone A'},
    )

    assert status['ready'] is True
    assert status['overall_status'] == 'พร้อมใช้งาน'
    assert status['counts'] == {'black': 2, 'white': 1, 'yellow': 1}
    assert status['selected_job'] == 'สีดำ'
    assert status['selected_place'] == 'โซน A'
    assert all('pose' not in key and 'raw' not in key for key in status)
    assert {check['label'] for check in status['checks']} >= {
        'หุ่นยนต์', 'กล้อง', 'ความลึก', 'การคาลิเบรต', 'หัวดูด',
    }


def test_operator_fault_codes_have_actionable_thai_messages():
    message = DobotWebNode._operator_fault_message({
        'blockers': ['CAMERA_NOT_READY'],
    })
    assert 'USB 3' in message
    assert 'กล้อง' in message


@pytest.mark.parametrize('alarm_state', [
    {'alarm_state_fresh': True, 'no_critical_alarm': False, 'alarm_codes': [45, 48]},
    {'alarm_state_fresh': False, 'no_critical_alarm': True, 'alarm_codes': []},
    {'alarm_state_fresh': True, 'no_critical_alarm': True, 'alarm_codes': [45]},
    {},
])
def test_operator_robot_not_ready_when_alarms_active_or_unknown(alarm_state):
    node = _node_for_operator_status()
    node.status = lambda: {
        'motion': {'active_goal': False, 'vision_sequence_active': False},
        'ros': {'ptp_action_ready': True, 'suction_ready': True, **alarm_state},
    }
    status = node.operator_status()
    robot = next(check for check in status['checks'] if check['key'] == 'robot')
    assert not status['ready']
    assert not robot['ok']
    assert 'alarm' in robot['reason']
    assert status['fault_message'] == robot['reason']
    for code in alarm_state.get('alarm_codes', []):
        assert str(code) in robot['reason']


def test_operator_start_refuses_failed_preflight_before_motion():
    node = _node_for_operator_status()
    node._operator_preflight = lambda job, place: {'ready': False}
    node.vision_pick_selected = lambda *args, **kwargs: pytest.fail('motion started')

    with pytest.raises(ValueError, match='ระบบไม่พร้อมใช้งาน'):
        DobotWebNode.operator_start(node, {'job': 'black', 'place_id': 'Zone A'})


def test_operator_stop_propagates_to_vision_robot_abort():
    node = _node_for_operator_status()
    called = []
    node.vision_cancel = lambda: called.append(True) or {'requested': True}
    node._operator_job['active'] = True

    result = DobotWebNode.operator_stop(node)

    assert called == [True]
    assert node._operator_cancel_event.is_set()
    assert node._operator_job['state'] == 'STOPPING'
    assert result['requested'] is True


def test_stop_cancels_calibration_even_if_robot_cancellation_fails():
    node = SimpleNamespace(
        _request_control_stop=Mock(return_value=True), calibration_cancel_client=object(),
        _request_calibration_cancel=Mock(), cancel_move=Mock(side_effect=RuntimeError('robot offline')))
    with pytest.raises(RuntimeError, match='robot offline'):
        DobotWebNode.vision_cancel(node)
    node._request_calibration_cancel.assert_called_once()


def test_operator_stop_latches_startup_to_prevent_automatic_restart():
    node = _node_for_operator_status()
    node._integration_lock = threading.RLock()
    node._startup_machine = SimpleNamespace(stop=Mock())
    node.vision_cancel = Mock(return_value={'requested': True})
    DobotWebNode.operator_stop(node)
    node._startup_machine.stop.assert_called_once_with('operator STOP')


@pytest.mark.parametrize('state', ['PREFLIGHT', 'WAITING_FOR_OPERATOR_AUTHORIZATION', 'MOVING', 'PAUSED', 'SAVING'])
def test_home_and_manual_motion_cannot_overlap_calibration(state):
    node = object.__new__(DobotWebNode)
    node._calibration_status = {'automatic_calibration': {'state': state}}
    node._operation_is_active = lambda: False
    with pytest.raises(RuntimeError, match='Calibration owns motion'):
        node.send_move({})
    with pytest.raises(RuntimeError, match='Cannot HOME'):
        node.call_homing()


def test_operator_is_default_and_engineer_page_is_removed():
    app = create_app(type('Node', (), {'api_token': ''})())
    routes = {
        route.path: route.endpoint
        for route in app.routes
        if hasattr(route, 'endpoint')
    }

    assert 'หน้าควบคุมผู้ปฏิบัติงาน' in routes['/']()
    assert '/engineer' not in routes
    assert '/api/operator/status' in routes
    assert '/api/operator/start' in routes
    assert '/api/operator/stop' in routes
    assert '/api/operator/sweep' in routes
    assert 'id="sweepButton"' in routes['/']()


@pytest.mark.parametrize('outcome, expected_j1', [
    ('success', [79.0, -64.0, 12.5]),
    ('rejected', [79.0, -64.0]),
    ('aborted', [79.0, -64.0]),
    ('stopped', [79.0]),
    ('stale', []),
])
def test_base_sweep_uses_live_limits_and_waits_for_each_leg(outcome, expected_j1):
    node = _node_for_operator_status()
    node.auto_center_only = False
    node._motion_admission_lock = threading.Lock()
    node._goal_lock = threading.Lock()
    node._operation_is_active = lambda: False
    node._motion_is_authorized = lambda: True
    node._active_goal_handle = None
    node._latest_joints_deg = [12.5, 30.0, 40.0, 5.0]
    node._latest_joints_time = time.monotonic() - (2 if outcome == 'stale' else 0)
    limits = SimpleNamespace(values=[
        ParameterValue(type=ParameterType.PARAMETER_INTEGER_ARRAY, integer_array_value=[-65, 80]),
        ParameterValue(type=ParameterType.PARAMETER_BOOL, bool_value=True),
    ])
    node.sweep_limits_client = Mock()
    node._wait_for_future = Mock(return_value=limits)
    dispatched = []

    def send_move(payload, *, wait_for_result):
        assert wait_for_result
        assert node._control_snapshot()['owner'] == 'base_sweep'
        dispatched.append(payload['target_pose'])
        if outcome == 'stopped':
            node._request_control_stop()
            node._acknowledge_control_stop()
        if outcome == 'rejected' and len(dispatched) == 2:
            return {'accepted': False}
        if outcome == 'aborted' and len(dispatched) == 2:
            return {'accepted': True, 'status': GoalStatus.STATUS_ABORTED}
        return {'accepted': True, 'status': GoalStatus.STATUS_SUCCEEDED}

    node._send_move = send_move
    if outcome == 'success':
        assert node.sweep_base()['success']
    else:
        with pytest.raises(RuntimeError):
            node.sweep_base()
    assert dispatched == [[j1, 30.0, 40.0, 5.0] for j1 in expected_j1]
    assert node._control_snapshot()['state'] == 'IDLE'
    assert not node._motion_admission_lock.locked()
