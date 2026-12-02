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

Hardware Auto Center defaults to blocked. Copy
[the uncommissioned trial template](../config/auto-center-commissioning.example.yaml)
to a station-specific file outside the source release. The template allows at
most one admitted probe once the station is commissioned. Its ratios and
clearance are proposed settings and require station review.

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

Build a versioned overlay from a dedicated release checkout with the existing
Jazzy workspace install as underlay. Keep the previous unit environment and
previous source/install available, including the original checkout when the
underlay uses symlink installs. Avoid concurrent production launches.

```bash
source /opt/ros/jazzy/setup.bash
source /home/jetson/arm_magician_ws/install/setup.bash
# Run in the release checkout. Choose a new persistent path for RELEASE.
colcon --log-base "$RELEASE/log" build --base-paths src/magician_ros2 \
  --build-base "$RELEASE/build" --install-base "$RELEASE/install" \
  --allow-overriding dobot_vision_yolo dobot_vision_rgbd dobot_motion dobot_web_interface \
  --packages-select dobot_vision_yolo dobot_vision_rgbd dobot_motion dobot_web_interface
source "$RELEASE/install/local_setup.bash"
ros2 launch dobot_web_interface dobot_auto.launch.py --show-args
```

The existing `dobot-magician.service` uses `config/dobot-autostart.env`.
During an authorized idle-cell deployment, use the updated startup script and
set `DOBOT_RELEASE_SETUP` to the versioned `install/local_setup.bash`.
Set `DOBOT_VISUAL_SERVO_CONFIG` to the reviewed station file and configure
`DOBOT_MAINTENANCE_TOKEN` using the station's secure environment. Keep
`STARTUP_AUTO_MOTION=false`, `STARTUP_AUTO_RECALIBRATE=false`,
`MAGICIAN_TOOL=suction_cup` and the Orbbec/object-fusion launch enabled. For an
Auto Center-only station, use `STARTUP_AUTO=false` to keep the separate
calibrated startup workflow idle. Restart the existing user unit once approved.

```bash
systemctl --user restart dobot-magician.service
systemctl --user status dobot-magician.service
journalctl --user -u dobot-magician.service -b -n 100 --no-pager
ros2 action info /PTP_action
ros2 interface show dobot_msgs/action/PointToPoint
ros2 topic info /dobot_pose_raw
ros2 topic info /dobot_TCP
ros2 topic info /joint_states
ros2 topic info /dobot_joint_states
ros2 topic info /dobot_alarms
ros2 topic hz /camera/color/image_raw
ros2 topic hz /dobot_vision/auto_center_rgb
ros2 service type /dobot_visual_servo_validation_service
ros2 service type /dobot_homing_service
curl -fsS http://127.0.0.1:8080/auto-center -o /tmp/dobot-auto-center.html
curl -fsS http://127.0.0.1:8080/api/visual_servo/center/status | python3 -c \
  'import json, sys; s=json.load(sys.stdin); s.pop("preview_jpeg", None); print(s)'
```

A settings or code rollback should take place with the cell idle or safely
isolated. Restore the previous service environment and startup script/release,
then restart the same unit. Inspect package prefixes, the runtime status and the
journal before re-authorizing motion. Archive `[AUTO_CENTER]` and PTP logs
with the station's hardware evidence. The template and software regression
tests carry no measured stopping distance, stopping time or hardware result.
