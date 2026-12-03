"""Fixed-Z/R image-based visual servo using measured XY displacement."""
import numpy as np

from .visual_servo_controller import AdaptiveIBVS, SafeStop


TOLERANCE_PX = 12.
STABLE_FRAMES = 5
POSE_TOLERANCE = .2
MOVE_TOLERANCE_MM = .35
MIN_STEP_MM = .3


class CenterStop(SafeStop):
    def __init__(self, state, message):
        super().__init__(message)
        self.state = state


class AutoCenter(AdaptiveIBVS):
    def __init__(self, config, transport):
        super().__init__(config, transport)
        self.corrections = 0
        self.stable_frames = 0
        self.last_move = None
        self.anchor = None
        self.adaptation = 1.
        self.effective_gain = None
        self.effective_damping = None

    def _check_model(self):
        if not np.isfinite(self.jacobian).all():
            raise CenterStop('FAULT', 'Image Jacobian contains a nonfinite value')
        singular = np.linalg.svd(self.jacobian, compute_uv=False)
        self.condition = float(singular[0] / max(singular[-1], 1e-12))
        if singular[-1] < self.config.min_response or self.condition > self.config.max_condition:
            raise CenterStop('FAULT', 'Image Jacobian is singular or ill-conditioned')

    def _step(self, before, delta, phase):
        c = self.config
        length = np.linalg.norm(delta)
        if not np.isfinite(length) or not MIN_STEP_MM <= length <= c.max_step_mm + 1e-6:
            raise CenterStop('FAULT', 'XY correction is outside the effective step range')
        if (self.iterations >= c.max_iterations
                or self.travel + length + MOVE_TOLERANCE_MM > c.max_travel_mm):
            raise CenterStop('WORKSPACE_LIMIT', 'XY iteration or travel limit reached')
        target = np.r_[before.tcp[:2] + delta, self.anchor[2:]]
        self.transition(phase)
        self.io.check(before, target)
        self.transition('MOVE_XY')
        self.iterations += 1
        if phase != 'ONLINE_IDENTIFICATION':
            self.corrections += 1
        settled = self.io.move(target, c.velocity_ratio, c.acceleration_ratio)
        self.transition('VERIFY_IMAGE')
        after = self.io.observe(max(settled, before.rgb_stamp))
        self.latest = after
        dx = after.tcp[:2] - before.tcp[:2]
        self.last_move = dx.tolist()
        self.travel += float(np.linalg.norm(dx))
        if (after.rgb_stamp <= max(settled, before.rgb_stamp)
                or not np.array_equal(after.reference, before.reference)):
            raise CenterStop('CAMERA_TIMEOUT', 'Expected a new post-settle RGB exposure')
        if (np.max(np.abs(after.tcp[2:] - self.anchor[2:])) > POSE_TOLERANCE
                or np.linalg.norm(dx - delta) > MOVE_TOLERANCE_MM
                or np.linalg.norm(dx) < .1):
            raise CenterStop('FAULT', 'Measured TCP did not achieve the fixed-Z/R XY move')
        self.transition('UPDATE_ERROR')
        return after, dx, after.feature[:2] - before.feature[:2]

    def _adaptive_correction(self, observation, error):
        c, j = self.config, self.jacobian
        confidence = np.clip(observation.confidence, c.minimum_confidence, 1.)
        conditioning = np.clip((self.condition - 1.) / (c.max_condition - 1.), 0., 1.)
        self.effective_gain = float(c.gain * self.adaptation * confidence)
        self.effective_damping = float(c.damping * (1. + 2. * conditioning + 2. * (1. - confidence)))
        delta = -self.effective_gain * j.T @ np.linalg.solve(
            j @ j.T + self.effective_damping**2 * np.eye(2), error)
        scale = np.clip(np.max(np.abs(error)) / (3 * TOLERANCE_PX), .4, 1.)
        bound = min(c.max_step_mm, max(MIN_STEP_MM, c.max_step_mm * scale * confidence))
        return delta * min(1., bound / max(np.linalg.norm(delta), 1e-12))

    def run(self):
        self.transition('DETECT_TARGET')
        obs = self.io.observe(0.)
        self.latest = obs
        if self.anchor is None:
            self.anchor = obs.tcp.copy()
        self.transition('LOCK_TARGET')
        self.transition('AUTO_CENTER')
        columns, responses = [], []
        previous_stable_pose = None
        stable_sequence = None
        while True:
            error = obs.feature[:2] - obs.reference
            if np.max(np.abs(error)) <= TOLERANCE_PX:
                if type(obs.sequence) is not int or obs.sequence < 1:
                    raise CenterStop('CAMERA_TIMEOUT', 'Missing RGB frame sequence during convergence')
                if previous_stable_pose is None:
                    previous_stable_pose = obs.tcp.copy()
                if np.max(np.abs(obs.tcp - previous_stable_pose)) > .1:
                    raise CenterStop('FAULT', 'TCP moved during centered-frame verification')
                if stable_sequence is not None and obs.sequence != stable_sequence + 1:
                    self.stable_frames = 0
                stable_sequence = obs.sequence
                self.stable_frames += 1
                if self.stable_frames >= STABLE_FRAMES:
                    self.transition('CENTERED')
                    return
                next_obs = self.io.observe(obs.rgb_stamp)
                if (next_obs.rgb_stamp <= obs.rgb_stamp
                        or not np.array_equal(next_obs.reference, obs.reference)):
                    raise CenterStop('CAMERA_TIMEOUT', 'Repeated RGB exposure during convergence')
                obs = self.latest = next_obs
                continue
            self.stable_frames = 0
            stable_sequence = None
            previous_stable_pose = None
            c = self.config
            if len(columns) < 2:
                delta = np.eye(2)[len(columns)] * c.initial_probe_mm
                delta = self.io.probe_delta(obs, delta)
                obs, dx, du = self._step(obs, delta, 'ONLINE_IDENTIFICATION')
                if np.linalg.norm(du) < c.min_response:
                    raise CenterStop('FAULT', 'XY probe produced insufficient image response')
                if np.linalg.norm(obs.feature[:2] - obs.reference) > np.linalg.norm(error) + c.track_gate_px / 2:
                    raise CenterStop('FAULT', 'Pixel error grew excessively during identification')
                columns.append(dx)
                responses.append(du)
                if len(columns) == 2:
                    x = np.column_stack(columns)
                    if np.linalg.cond(x) > 10:
                        raise CenterStop('FAULT', 'Measured XY probes were not independent')
                    self.jacobian = np.linalg.solve(x.T, np.column_stack(responses).T).T
                    self._check_model()
                continue
            j = self.jacobian
            delta = self._adaptive_correction(obs, error)
            obs, dx, du = self._step(obs, delta, 'AUTO_CENTER')
            new_error = obs.feature[:2] - obs.reference
            progress = np.linalg.norm(error) - np.linalg.norm(new_error)
            if progress < -2. or (progress < .1 and np.max(np.abs(new_error)) > TOLERANCE_PX):
                raise CenterStop('FAULT', 'Pixel error increased or alignment made no progress')
            residual = du - j @ dx
            if np.linalg.norm(residual) > max(2., .75 * np.linalg.norm(du)):
                raise CenterStop('FAULT', 'Observed motion disagrees with the local image Jacobian')
            relative_residual = np.linalg.norm(residual) / max(1., np.linalg.norm(j @ dx))
            desired_adaptation = np.clip(1. - relative_residual, .45, 1.)
            self.adaptation = .7 * self.adaptation + .3 * desired_adaptation
            self.jacobian = j + .5 * np.outer(residual, dx) / np.dot(dx, dx)
            self.model_updates += 1
            self._check_model()

    def status(self):
        status = super().status()
        if self.latest is not None and not np.isfinite(self.latest.feature[2]):
            status['depth_mm'] = None
        return dict(status, corrections=self.corrections, stable_frames=self.stable_frames,
                    last_move_mm=self.last_move, effective_gain=self.effective_gain,
                    effective_damping=self.effective_damping)
