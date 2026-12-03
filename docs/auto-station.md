# Auto Station and Auto Center

Open `/auto-center`. The station automatically checks the ROS graph, live
hardware identity, firmware, TCP, joints, alarms, HOME, camera and saved
profile. **RECHECK STATION** is available after a latched device fault and
clears it only when live checks recover. These checks are read-only. Once the
station is ready, the authorized operator clicks **AUTO CENTER**
with the cell clear and physical E-STOP available. A single detected object is
selected automatically. When several eligible objects are visible, choose one in
the image. The runtime locks that target before any movement and checks its
identity during a fixed-height observation move. Loss or ambiguity stops the
run and requires a new start from a fresh preview.
**STOP** remains accessible throughout.

Enter the Maintenance token when prompted if the browser has no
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
  the center. The measured Broyden update, travel limits and five consecutive
  frames within ±12 pixels on both axes still apply.

Complete the station's separate operator HOME procedure before starting
Auto Center. The web interface verifies the measured HOME endpoint at rest.
Auto Center keeps Z/R fixed from its first XY motion through convergence.
Software STOP for the action is separate from the physical E-STOP.

## First commissioning or a changed station

1. Open Guided Commissioning and resolve the displayed blockers.
   See the [physical survey and acceptance procedure](auto-center-hardware.md)
   for measurement methods. The previous calibration workspace evidence may
   inform the survey. It carries no automatic approval for Auto Center,
   observation transit, or stopping.
   Set `DOBOT_VISION_WORKSPACE_PATH` in the service environment to the existing
   operator-approved workspace-guard YAML with real motion authorized. The
   repository default keeps real motion disabled.
2. With the cell isolated or under the station operator's physical controls,
   verify the full-arm and assembly envelope, soft workspace, workpiece and
   fixtures. Measure actual STOP, E-STOP and settling at the approved operating
   ratios. Have the operator verify the fixed-height transits to the intended
   observations within the allowed reachability radius. If using RGB-only,
   verify clearance for the permitted workpieces without using target depth.
3. At a verified stationary observation with a detectable target, open
   Guided Commissioning reads the robot/camera identities, RGB resolution, HOME
   settings and TCP from the live station. Enter the measured envelope, stop
   data, approved trial limits and evidence reference. **ตรวจ TCP และเส้นทาง Probe**
   checks the observed pose and candidate probe reach through the existing
   IK/joint/collision validators. After the physical checks, attest and use
   **บันทึกผลตรวจรับ**. Repeat the plan check if the inputs or pose change.
4. The service saves the versioned profile atomically in
   `~/.config/dobot/station_profile.yaml` by default. The service may set
   `DOBOT_STATION_PROFILE` to another persistent local path. Use the same path
   in the web and PTP processes. Keep permissions restricted to the station
   account. Back up the file and physical evidence with the release. The service
   reloads the profile automatically on subsequent starts. An expired graph lease, mismatched
   binding or invalidated record always blocks the next hardware run.
5. During authorized acceptance, capture actual action goals, raw/stamped
   TCP, joint/alarm samples, Orbbec frames, stop distance/time and operator
   confirmation. Try the current view, a fallback observation, and loss of
   RGB/target or transport. Verify STOP during an authorized move before
   accepting the release. After a fault the service can rediscover streams
   and interfaces but cannot silently resume movement. Resolve alarms, stop
   and physical reference faults before authorizing a new run.

Use the [Jetson Host deployment and acceptance runbook](auto-center-host.md)
to build, activate and verify the service before hardware acceptance.
