from dataclasses import replace

import numpy as np
import pytest

from dobot_vision_yolo.auto_center import AutoCenter, CenterStop
from dobot_vision_yolo.visual_servo_controller import Observation, ServoConfig


class MeasuredMotion:
    def __init__(self, jacobian, error=(42., -33.)):
        self.pose = np.array([220., 0., 160., 12.])
        self.origin = self.pose.copy()
        self.jacobian = np.asarray(jacobian)
        self.error = np.array(error)
        self.stamp = 0.
        self.moves = []
        self.observations = 0
        self.checked = None

    def observe(self, after_stamp):
        self.stamp = max(self.stamp, after_stamp) + .1
        self.observations += 1
        center = np.array([320., 240.])
        uv = center + self.error + self.jacobian @ (self.pose - self.origin)[:2]
        return Observation(np.r_[uv, np.nan], center, self.pose.copy(), self.stamp, 0.,
                           .95, [0, 0, 30, 30], self.observations)

    def probe_delta(self, observation, delta):
        return delta

    def check(self, observation, target):
        np.testing.assert_array_equal(target[2:], self.origin[2:])
        np.testing.assert_array_equal(observation.tcp, self.pose)
        self.checked = target.copy()

    def move(self, target, velocity, acceleration):
        np.testing.assert_array_equal(target, self.checked)
        self.moves.append(target.copy())
        self.pose[:2] += .94 * (target[:2] - self.pose[:2])
        self.stamp += .1
        return self.stamp


@pytest.mark.parametrize('jacobian', [
    [[-5, 0], [0, -5]],       # Camera axes parallel to robot axes.
    [[5, 0], [0, -5]],        # Reversed X.
    [[-5, 0], [0, 5]],        # Reversed Y.
    [[0, 5], [-5, 0]],        # 90 degree camera rotation.
    [[3, 4], [-2, 6]],        # Coupled axes.
])
def test_convergence_uses_measured_xy_and_maintains_z_and_r(jacobian):
    motion = MeasuredMotion(jacobian)
    center = AutoCenter(ServoConfig(), motion)
    center.run()
    assert center.state == 'CENTERED'
    assert 'ONLINE_IDENTIFICATION' in center.history
    assert center.stable_frames == 5 and center.corrections > 0
    assert np.max(np.abs(center.latest.feature[:2] - center.latest.reference)) <= 12
    np.testing.assert_allclose(center.jacobian, jacobian, atol=1e-10)
    assert len(motion.moves) == center.corrections + 2


def test_already_centered_observes_five_distinct_frames_without_probe_or_depth():
    motion = MeasuredMotion(np.eye(2), error=(12., -12.))
    center = AutoCenter(ServoConfig(), motion)
    center.run()
    assert center.state == 'CENTERED'
    assert center.jacobian is None
    assert len(motion.moves) == 0
    assert motion.observations == 5


def test_preview_gap_restarts_centered_frame_count():
    motion = MeasuredMotion(np.eye(2), error=(0., 0.))
    observe = motion.observe

    def with_gap(stamp):
        observation = observe(stamp)
        if observation.sequence >= 3:
            observation.sequence += 1
        return observation

    motion.observe = with_gap
    center = AutoCenter(ServoConfig(), motion)
    center.run()
    assert motion.observations == 7


def test_centered_verification_requires_frame_sequence():
    motion = MeasuredMotion(np.eye(2), error=(0., 0.))
    observe = motion.observe

    def unsequenced(stamp):
        observation = observe(stamp)
        observation.sequence = None
        return observation

    motion.observe = unsequenced
    center = AutoCenter(ServoConfig(), motion)
    with pytest.raises(CenterStop, match='Missing RGB frame sequence'):
        center.run()
    assert center.stable_frames == 0 and not motion.moves


def test_singular_jacobian_stops_after_identification():
    motion = MeasuredMotion([[4, 8], [2, 4]])
    center = AutoCenter(ServoConfig(), motion)
    with pytest.raises(CenterStop, match='singular'):
        center.run()
    assert len(motion.moves) == 2


def test_stale_frame_cannot_verify_motion():
    motion = MeasuredMotion(np.eye(2))
    observe = motion.observe

    def reuse(stamp):
        observation = observe(stamp)
        if stamp:
            observation.rgb_stamp = stamp
        return observation

    motion.observe = reuse
    with pytest.raises(CenterStop, match='post-settle'):
        AutoCenter(ServoConfig(), motion).run()
    assert len(motion.moves) == 1


def test_workspace_rejection_never_dispatches():
    motion = MeasuredMotion(np.eye(2))
    motion.check = lambda *_: (_ for _ in ()).throw(CenterStop('WORKSPACE_LIMIT', 'outside workspace'))
    with pytest.raises(CenterStop, match='outside workspace'):
        AutoCenter(ServoConfig(), motion).run()
    assert not motion.moves


def test_measured_travel_budget_limits_further_steps():
    motion = MeasuredMotion(np.eye(2) * 4)
    with pytest.raises(CenterStop, match='travel limit'):
        AutoCenter(replace(ServoConfig(), max_travel_mm=1.5), motion).run()
    assert len(motion.moves) == 1


def test_gain_damping_and_step_respond_to_confidence_and_error():
    motion = MeasuredMotion(np.eye(2))
    controller = AutoCenter(ServoConfig(), motion)
    controller.jacobian = np.diag([3., 1.])
    controller._check_model()
    obs = motion.observe(0.)
    far = controller._adaptive_correction(obs, np.array([60., 30.]))
    gain, damping = controller.effective_gain, controller.effective_damping
    obs.confidence = .72
    near = controller._adaptive_correction(obs, np.array([13., 8.]))
    assert np.linalg.norm(near) < np.linalg.norm(far)
    assert controller.effective_gain < gain
    assert controller.effective_damping > damping
