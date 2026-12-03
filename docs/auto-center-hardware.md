# Dobot hardware Auto Center

For normal operation, profile storage and the commissioning UI, see
[Auto Station](auto-station.md). This guide records the physical survey and
acceptance procedure for the XY servo. Use the station-approved operator
path for equipment setup and the first supervised trials. **STOP** stays
visible while commands are pending. If the page reports that stopping is
unconfirmed, use the station's physical E-STOP.

## Robot and image feedback

The browser calls `POST /api/visual_servo/center` with a selection from a stamped
RGB preview. The web process reserves the existing motion owner and uses the
existing `/PTP_action` server for linear Cartesian goals. It opens no serial
device. `/dobot_pose_raw` supplies X/Y/Z in metres and native R in degrees.
The web adapter converts X/Y/Z to millimetres. It also checks source-stamped
`/dobot_TCP` and `/joint_states`, native `/dobot_joint_states`, and
`/dobot_alarms`. The strict `/dobot_visual_servo_validation_service` checks the
linear path with the existing inverse kinematics, joint, collision and ground
checks. The PTP server requires distinct post-dispatch telemetry samples at the
goal before returning success. Its cancellation handler invokes the existing
acknowledged force-stop, queue-clear and restart commands.

The object-fusion process publishes RGB centroid, box, confidence, exposure
timestamp and matching JPEG on `/dobot_vision/auto_center_rgb` from its RGB
callback. RGB processing requires neither CameraInfo nor a synchronized depth
message. A fresh, registered depth measurement is used when the associated
detection and exposure match. A surveyed station can explicitly authorize
fallback to RGB-only if depth frames are unavailable. The production service
continues to require the Orbbec USB identity, SuperSpeed topology and RGB health.
Calibrated picking retains its independent depth and calibration checks.

The controller locks the selected silhouette by class, overlap, size and
centroid, with depth consistency when available. Ambiguity, loss, stale
feedback, excessive error growth, ill-conditioning and exhausted motion
budgets terminate the session. If the target already meets the pixel tolerance,
the controller waits for fresh stationary frames without a probe. Otherwise it
makes up to two bounded XY probes. It estimates a local 2×2 image Jacobian from
the *measured* TCP displacements and RGB centroid changes. Corrections use damped
least squares and a bounded Broyden update with a residual check. Each command
holds the original Z and R setpoints. After each accepted movement the adapter
requires a terminal result, fresh stable native TCP feedback across the measured
settling interval and an RGB exposure after that interval. **CENTERED** requires
five consecutive detector frames within ±12 px on **both** axes. Uncertain
motion latches a control fault. A new run learns a new local Jacobian.

## Commissioning and hardware acceptance

Hardware Auto Center defaults to blocked. Use Guided Commissioning to record
the approved measurements. The
[uncommissioned trial template](../config/auto-center-commissioning.example.yaml)
illustrates a one-probe trial. Its proposed ratios and clearance require station
review and operator measurements before use.

1. With power isolated as appropriate, survey and record the free-volume box in
   robot-base millimetres. Include actual table and fixture heights, the
   workpiece as an obstacle, installed camera/carrier/suction cup, and cable
   routing over the intended arm sweep. Measure the radius of the complete
   assembly about the TCP. The box is eroded by that radius, clearance and stop
   margin. Confirm physical clearance for the full arm with the suction-cup
   collision model at the chosen observation pose and along the intended local
   XY paths. Confirm the independent workspace guard on the station authorizes
   real motion within this cell. Record the installation and evidence IDs.
2. With station-operator authorization and a cleared and restricted test area,
   verify the physical E-STOP first. Use the existing guarded manual controls
   at approved test ratios. Measure displacement and time from STOP request
   through actual rest along worst-case relevant XY travel directions and
   loads. Use timestamped device feedback and independent physical observation
   or recording. Include telemetry delay and measurement uncertainty. Record
   physical E-STOP and software action-cancel measurements separately. Put the
   conservative distance and time in `center_stop_margin_mm` and
   `center_stop_settle_sec`. Choose `clearance_mm` and `stop_depth_mm` from the
   assembly/sensor evidence. For RGB-only, specifically verify that the fixed-Z
   swept volume is safe for every allowed workpiece arrangement without using
   depth. Set `center_allow_rgb_only` only if that verification passes.
3. Enter the observation pose, measured limits and evidence reference. Set
   `geometry_confirmed` and `center_commissioned` after the recorded checks
   pass. HOME explicitly and use the approved manual path. A HOME-only request
   uses `POST /api/homing?move_to_observation=false`. Confirm the measured pose
   before selecting a target. Start with the one-probe budget and an off-centre
   target. Verify the driver received a MOVL from the button, the actual TCP
   moved in XY with Z/R within 0.2 mm/deg, and the next image was captured
   after verified rest. Verify STOP during a separately authorized bounded
   trial and record the cancel result, stop distance/time and final pose.
4. Extend the budget only after the single-probe and stop trials pass. Verify
   an already-centred start sends zero goals. Test an off-centre target through
   the approved travel range, including the installed camera orientation.
   Record the two measured probe vectors and image changes, correction count,
   exposure stamps, actual TCP and five consecutive with both pixel errors
   within ±12. Verify target loss and camera timeout under the approved test
   plan, using low-speed, bounded moves and physical E-STOP supervision.
   Record the actual tests performed, operator, station ID and release revision
   before declaring the station ready.

## Rollback-capable deployment and inspection

Use the [Jetson Host runbook](auto-center-host.md) to build the overlay, verify
the service and browser assets, inspect the live ROS graph and record each
supervised acceptance case by Run ID.
