# Auto Station and Auto Center

Open `/auto-center`. **START SYSTEM** checks the ROS graph, live device identity,
firmware, pose, joints, alarms, HOME, camera and approved station profile. It sends
no motion or actuator command. The status panel updates as read-only checks
recover. Once the station is ready, the authorized operator clicks **AUTO CENTER**
with the cell clear and physical E-STOP available. A single detected object is
selected automatically. When several eligible objects are visible, choose one in
the image. After an observation move the previous image selection expires. If
the new view is ambiguous, select the target from that view and start again.
**STOP** remains accessible throughout.

Set the Maintenance credential in Advanced Settings if the browser has no
existing authenticated Maintenance session. Day-to-day operation requires no
coordinates, camera orientation, gain, Jacobian, marker or transform. Mutating
motion and commissioning endpoints retain operator authentication.

## What the station verifies

- The ROS graph must expose one PTP server, one validator, one firmware HOME
  provider and unique publishers for the required Dobot and camera telemetry.
  The action client verifies the action endpoints, including cancellation.
- The Orbbec device-info service identifies the namespace for RGB, depth and
  CameraInfo. The detector identifies its RGB input in each detection packet.
  The manager compares device info, USB identity/protection, stream frame and
  resolution. The existing launch configures the web and detector nodes from
  the camera namespace. External launch graphs must bind those inputs to the
  discovered Orbbec camera.
- The existing state updater reads Dobot serial, firmware and device time
  through the existing driver transport. The manager checks input freshness,
  alarms and device clock continuity. It checks the validator's live joint
  limits, collision and ground settings. Unknown hardware, multiple providers
  or invalid settings block the affected readiness state.
- The saved profile binds these values, the tool/base, workspace guard,
  observation poses, firmware HOME configuration, application limits,
  range/clearance and measured stop timing to a verification record. Hardware
  changes, parameter changes and incompatible stream resolution invalidate
  that binding. A moved bracket, cable or fixture can leave its digital identity
  unchanged. Invalidate the profile in Advanced Settings before reusing the
  cell after any such change.
- Current pose is reused when it is within a commissioned observation range,
  has a usable view and passes the available path and probe-margin checks.
  Otherwise the manager tries the nearest approved observation at the same Z/R
  with a verified straight XY transit. Transit counts against the XY travel
  budget. A new frame after verified settling establishes the target lock.
- Auto Center adapts gain and damping using target confidence, Jacobian
  conditioning and measured response mismatch. The step limit shrinks nearer
  the center. The measured Broyden update, travel limits and five fresh
  frames within ±12 pixels on both axes still apply.

Firmware HOME has its own physical trajectory. The production default leaves
automatic firmware HOME disabled. A station may opt into it using
`DOBOT_GUARDED_HOME=1` only after verifying the specific queued firmware HOME
path, its initial/terminal pose and cancellation behavior with the operator.
The runtime will dispatch it only from the recorded reference pose. The PTP
server checks the same verified local profile, measured pose and firmware HOME
endpoint, and requires queue completion and distinct stationary pose samples.
A pose outside the approved HOME start needs the operator's existing HOME
procedure. Legacy HOME acknowledgment alone does not prove rest. Software
STOP for the action is separate from the physical E-STOP.

## First commissioning or a changed station

1. Run START SYSTEM and resolve the checks displayed in Advanced Settings.
   See the [physical survey and acceptance procedure](auto-center-hardware.md)
   for measurement methods. The previous calibration workspace evidence may
   inform the survey. It carries no automatic approval for Auto Center,
   observation transit, or stopping.
2. With the cell isolated or under the station operator's physical controls,
   verify the full-arm and assembly envelope, soft workspace, workpiece and
   fixtures. Measure actual STOP, E-STOP and settling at the approved operating
   ratios. Have the operator verify the fixed-height transits to the intended
   observations within the allowed reachability radius. If using RGB-only,
   verify clearance for the permitted workpieces without using target depth.
3. At a verified stationary observation with a detectable target, open
   Advanced Settings and enter the measured station limits and evidence
   reference. **ตรวจแผน** checks the observed pose and candidate probe reach
   through the existing IK/joint/collision validators. It sends no motion.
   Repeat at a second approved view if needed. **บันทึกผลตรวจรับ** requires
   attestation for the physical checks and saves each measured observation.
   No YAML editing is needed. Before approving automatic HOME, separately
   record evidence for the device's queued HOME and physical cancel trial
   under the station operator's approved test procedure.
4. The service saves the versioned profile atomically in
   `~/.config/dobot/station_profile.yaml` by default. The service may set
   `DOBOT_STATION_PROFILE` to another persistent local path. Use the same path
   in the web and PTP processes. Keep permissions restricted to the station
   account. Back up the file and physical evidence with the release. START SYSTEM
   reloads the profile on subsequent starts. An expired graph lease, mismatched
   binding or invalidated record always blocks the next hardware run.
5. During authorized acceptance, capture actual action goals, raw/stamped
   TCP, joint/alarm samples, Orbbec frames, stop distance/time and operator
   confirmation. Try the current view, a fallback observation, and loss of
   RGB/target or transport. Verify STOP during an authorized move before
   accepting the release. After a fault the service can rediscover streams
   and interfaces but cannot silently resume movement. Resolve alarms, stop
   and physical reference faults before authorizing a new run.

## Release and runtime checks

Build a versioned overlay with `dobot_msgs`, `dobot_state_updater`,
`dobot_motion`, `dobot_kinematics`, `dobot_vision_rgbd`,
`dobot_vision_yolo` and `dobot_web_interface`. Deploy those packages together
because the action interface adds the guarded HOME mode. Keep the prior release
and the existing systemd environment for rollback. Use an authorized idle
window and the existing service. Keep boot motion disabled.

```bash
source /opt/ros/jazzy/setup.bash
source install/setup.bash
source "$RELEASE/install/local_setup.bash"
ros2 launch dobot_web_interface dobot_auto.launch.py --show-args
ros2 interface show dobot_msgs/action/PointToPoint
ros2 action info /PTP_action
ros2 topic echo /dobot_hardware_identity --once
ros2 service type /camera/get_device_info
ros2 service type /dobot_observation_validation_service
curl -fsS -X POST http://127.0.0.1:8080/api/visual_servo/station/check
journalctl --user -u dobot-magician.service -b -n 100
```

Rollback restores the previous release overlay, startup environment and its
profile copy while the cell is idle. The new station code does not convert the
previous hand-entered servo settings into physical verification.
