#!/usr/bin/env bash
set -eo pipefail
umask 077

workspace="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
state_dir="${DOBOT_AUTO_CENTER_STATE_DIR:-$HOME/.local/state/dobot/auto-center}"
service=dobot-magician.service
base_url=http://127.0.0.1:8080
dropin="$HOME/.config/systemd/user/$service.d/90-auto-center-release.conf"
credential_file="${DOBOT_MAINTENANCE_TOKEN_FILE:-$HOME/.config/dobot/web-token}"
web_source="$workspace/src/magician_ros2/dobot_web_interface/dobot_web_interface"
servo_source="$workspace/src/magician_ros2/dobot_vision_yolo/dobot_vision_yolo"

fail() { echo "$*" >&2; exit 1; }

source_ros() {
    source /opt/ros/jazzy/setup.bash || return 1
    source "$workspace/install/setup.bash" || return 1
    if [[ -n "${1:-}" ]]; then
        source "$1/install/local_setup.bash"
    fi
}

http() { curl --noproxy '*' -fsS --max-time 3 "$base_url$1"; }

fingerprint_release() {
    "$workspace/.venv/bin/python" - "$web_source" "$servo_source" "$1/install" <<'PY'
import hashlib
import inspect
import json
import sys
from pathlib import Path

from dobot_web_interface.web_interface import AutoCenter, AutoStation, VisualServoRuntime, create_app

web, servo, install = map(Path, sys.argv[1:])
for loaded in (create_app, AutoCenter, AutoStation, VisualServoRuntime):
    if not Path(inspect.getfile(loaded)).resolve().is_relative_to(install.resolve()):
        raise SystemExit('A backend module resolved outside the requested release overlay')
files = [web / name for name in ('web_interface.py', 'visual_servo_runtime.py', 'auto_station.py')]
files += [web / 'static' / name for name in ('auto_center.html', 'auto_center.js', 'visual_servo.css')]
files.append(servo / 'auto_center.py')
expected = {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in files}
app = create_app(None)
route = next(route for route in app.routes if route.path == '/api/visual_servo/center/version')
actual = route.endpoint()
if actual != expected:
    raise SystemExit('Source and built backend/assets differ')
print(json.dumps(expected, sort_keys=True))
PY
}

verify_web() {
    local release=$1 expected_js live_js page version
    version=$(http /api/visual_servo/center/version) || return 1
    python3 -c 'import json, sys; sys.exit(json.load(open(sys.argv[1])) != json.loads(sys.argv[2]))' \
        "$release/fingerprints.json" "$version" || return 1
    expected_js=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["auto_center.js"])' \
        "$release/fingerprints.json") || return 1
    live_js=$(http "/static/auto_center.js?v=${expected_js:0:16}" | sha256sum) || return 1
    [[ "${live_js%% *}" == "$expected_js" ]] || return 1
    page=$(http /auto-center) || return 1
    [[ "$page" == *"auto_center.js?v=${expected_js:0:16}"* ]] || return 1
    http /api/visual_servo/center/status >/dev/null
}

build_release() {
    local release
    mkdir -p "$state_dir/releases"
    release=$(mktemp -d "$state_dir/releases/$(date -u +%Y%m%dT%H%M%SZ)-XXXXXX")
    source_ros || fail 'ROS Jazzy and the canonical workspace underlay are required'
    cd "$workspace" || return 1
    local colcon_path
    colcon_path=$(command -v colcon) || fail 'colcon is required to build the overlay'
    "$workspace/.venv/bin/python" "$colcon_path" --log-base "$release/log" build --base-paths "$workspace/src/magician_ros2" \
        --build-base "$release/build" --install-base "$release/install" \
        --packages-select dobot_vision_yolo dobot_web_interface dobot_bringup \
        --allow-overriding dobot_vision_yolo dobot_web_interface dobot_bringup >&2 || return 1
    source "$release/install/local_setup.bash" || return 1
    fingerprint_release "$release" >"$release/fingerprints.json" || return 1
    "$workspace/.venv/bin/python" -m dobot_calibration.startup_preflight >&2 || return 1
    printf '%s\n' "$release"
}

deploy_release() {
    [[ "${1:-}" == --station-idle-confirmed && -n "${2:-}" ]] || \
        fail 'Deploy requires --station-idle-confirmed RELEASE [APPROVED_WORKSPACE_YAML]'
    local release guard project settings previous was_active=false changed=false
    local interlock="${DOBOT_HARDWARE_INTERLOCK_TOPIC:-}" serial="${DOBOT_AUTO_CENTER_SERIAL_PORT:-}"
    release=$(realpath -e "$2")
    guard="${3:-}"
    if [[ -f "$dropin" ]]; then
        # Preserve an explicit restriction from a previous deployment.
        local previous_env
        previous_env=$(sed -n 's/^EnvironmentFile="\(.*\)"$/\1/p' "$dropin")
        if [[ -r "$previous_env" ]]; then
            if [[ -z "$guard" ]]; then guard=$(sed -n 's/^DOBOT_VISION_WORKSPACE_PATH="\(.*\)"$/\1/p' "$previous_env"); fi
            if [[ -z "$interlock" ]]; then
                interlock=$(sed -n 's/^DOBOT_HARDWARE_INTERLOCK_TOPIC="\(.*\)"$/\1/p' "$previous_env")
            fi
            if [[ -z "$serial" ]]; then
                serial=$(sed -n 's/^DOBOT_AUTO_CENTER_SERIAL_PORT="\(.*\)"$/\1/p' "$previous_env")
            fi
        fi
    fi
    if [[ -n "$guard" ]]; then
        guard=$(realpath -e "$guard")
        [[ -f "$guard" && -r "$guard" ]] || fail 'Approved workspace guard must be a readable file'
    fi
    [[ -f "$release/fingerprints.json" && -r "$release/install/local_setup.bash" ]] || fail 'Build the release first'
    project=$(systemctl --user show "$service" -p WorkingDirectory --value) || fail 'Run deploy as the station user on the Jetson Host'
    settings=$(systemctl --user show "$service" -p ExecStart --value)
    [[ "$project" == "$workspace" && "$settings" == *"$workspace/scripts/start_dobot_autostart.sh"* ]] || \
        fail 'The installed service does not start the expected canonical workspace'
    if systemctl --user is-active --quiet "$service"; then
        was_active=true
        # Avoid racing a known job. The operator separately confirms physical rest.
        http /api/operator/status | python3 -c 'import json,sys; s=json.load(sys.stdin); sys.exit(s["operation"]["active"] or s["control"]["state"] != "IDLE")' \
            || fail 'Operator API is unavailable or reports activity. Stop the job before deployment.'
        local center
        if center=$(http /api/visual_servo/center/status 2>/dev/null); then
            python3 -c 'import json,sys; s=json.loads(sys.argv[1]); sys.exit(s.get("active") or s.get("control", {}).get("state") != "IDLE")' \
                "$center" || fail 'Auto Center/control must be IDLE before deployment'
        fi
    fi
    source_ros "$release"
    fingerprint_release "$release" | cmp - "$release/fingerprints.json" || fail 'Release differs from the current source. Rebuild before deploying.'
    if [[ ! -e "$credential_file" && ! -L "$credential_file" ]]; then
        mkdir -p "$(dirname "$credential_file")"
        (set -o noclobber; python3 -c 'import secrets; print(secrets.token_urlsafe(32))' >"$credential_file")
        printf 'Created private Maintenance token file %s\n' "$credential_file"
    fi
    "$workspace/.venv/bin/python" -c 'from dobot_web_interface.web_interface import read_maintenance_token; import sys; read_maintenance_token(sys.argv[1])' "$credential_file"
    if [[ -n "$guard" ]]; then
        "$workspace/.venv/bin/python" -c 'from dobot_vision_yolo.safety_guard import load_safety_config; import sys; sys.exit(not load_safety_config(sys.argv[1]).allow_real_motion)' \
            "$guard" || fail 'Approved workspace YAML must explicitly authorize real motion'
    fi
    # The drop-in uses literal, quoted environment-file values.
    for value in "$release" "$guard" "$credential_file" "$interlock" "$serial"; do
        [[ "$value" != *'"'* && "$value" != *$'\n'* && "$value" != *'\'* && "$value" != *'%'* ]] || \
            fail 'Use paths without quotes, percent signs, backslashes or newlines'
    done
    {
        printf 'DOBOT_RELEASE_SETUP="%s/install/local_setup.bash"\n' "$release"
        printf 'DOBOT_MAINTENANCE_TOKEN_FILE="%s"\n' "$credential_file"
        printf 'DOBOT_VISION_WORKSPACE_PATH="%s"\n' "$guard"
        if [[ -n "$interlock" ]]; then
            printf 'DOBOT_HARDWARE_INTERLOCK_TOPIC="%s"\n' "$interlock"
        fi
        if [[ -n "$serial" ]]; then
            printf 'DOBOT_AUTO_CENTER_SERIAL_PORT="%s"\n' "$serial"
        fi
        printf '%s\n' DOBOT_AUTO_CENTER_ONLY=true WEB_HOST=127.0.0.1 ROS_AUTOMATIC_DISCOVERY_RANGE=LOCALHOST \
            STARTUP_AUTO=false STARTUP_AUTO_RECALIBRATE=false STARTUP_AUTO_MOTION=false \
            START_BRINGUP=true START_CAMERA=true START_VISION=true START_OBJECT_FUSION=true START_CALIBRATION=false \
            ENABLE_CAMERA_PREVIEW=true MAGICIAN_TOOL=suction_cup VISION_MODE=eye_in_hand
    } >"$release/service.env"
    mkdir -p "$state_dir" "$(dirname "$dropin")"
    previous=$(mktemp "$state_dir/dropin-backup-XXXXXX")
    if [[ -f "$dropin" ]]; then cp -p "$dropin" "$previous"; fi
    # Restore the previous service selection if activation or verification fails.
    trap 'if $changed; then
        if [[ -s "$previous" ]]; then cp -p "$previous" "$dropin"; else rm -f "$dropin"; fi
        systemctl --user daemon-reload || true
        if $was_active; then systemctl --user restart "$service" || true
        else systemctl --user stop "$service" || true
        fi
    fi' EXIT
    changed=true
    printf '[Service]\nEnvironmentFile="%s/service.env"\n' "$release" >"$dropin.tmp"
    mv "$dropin.tmp" "$dropin"
    systemctl --user daemon-reload
    systemctl --user restart "$service"
    local deadline=$((SECONDS + 135))
    while ((SECONDS < deadline)); do
        if verify_web "$release" 2>/dev/null; then
            changed=false
            trap - EXIT
            printf 'Verified live Backend, JavaScript and HTML for %s\nPrevious drop-in backup %s\n' "$release" "$previous"
            return
        fi
        sleep 2
    done
    journalctl --user -u "$service" -n 40 --no-pager >&2 || true
    fail 'Live version verification failed. Restoring the previous service selection.'
}

inspect_runtime() {
    local pid topic status camera_names camera_rgb camera_depth result=0
    local -a dds_env
    probe() {
        printf '\n$'
        printf ' %q' "$@"
        printf '\n'
        "$@" || result=1
    }
    probe systemctl --user show "$service" -p ActiveState -p SubState -p MainPID -p FragmentPath -p DropInPaths
    probe ls -la /dev/serial/by-id
    if command -v lsusb >/dev/null; then probe lsusb; probe lsusb -t; fi
    source_ros
    pid=$(systemctl --user show "$service" -p MainPID --value 2>/dev/null || true)
    if [[ "$pid" =~ ^[1-9][0-9]*$ && -r "/proc/$pid/environ" ]]; then
        mapfile -d '' -t dds_env < <(python3 - "$pid" <<'PY'
import sys
from pathlib import Path

keys = {b'RMW_IMPLEMENTATION', b'ROS_DOMAIN_ID', b'ROS_AUTOMATIC_DISCOVERY_RANGE', b'ROS_LOCALHOST_ONLY',
        b'ROS_STATIC_PEERS', b'CYCLONEDDS_URI', b'FASTRTPS_DEFAULT_PROFILES_FILE'}
for item in Path('/proc', sys.argv[1], 'environ').read_bytes().split(b'\0'):
    if item.partition(b'=')[0] in keys:
        sys.stdout.buffer.write(item + b'\0')
PY
)
        if (( ${#dds_env[@]} )); then export "${dds_env[@]}"; fi
    fi
    probe http /api/visual_servo/center/version
    status=$(http /api/visual_servo/center/status) || result=1
    if [[ -n "$status" ]]; then
        camera_names=$(python3 -c '
import json, sys
s = json.load(sys.stdin)
s.pop("preview_jpeg", None)
print(json.dumps(s, indent=2), file=sys.stderr)
camera = (s.get("station") or {}).get("interfaces", {}).get("camera", {})
print(camera.get("rgb", "/camera/color/image_raw"))
print(camera.get("depth", "/camera/depth/image_raw"))
' <<<"$status") || result=1
    fi
    camera_rgb="${camera_names%%$'\n'*}"
    camera_depth="${camera_names##*$'\n'}"
    probe timeout 9s ros2 node list --no-daemon
    probe timeout 9s ros2 action info /PTP_action
    probe timeout 9s ros2 service type /dobot_visual_servo_validation_service
    probe timeout 9s ros2 service type /dobot_observation_validation_service
    probe timeout 9s ros2 service type /dobot_homing_service
    probe timeout 9s ros2 topic echo "${camera_rgb:-/camera/color/image_raw}" sensor_msgs/msg/Image --qos-reliability best_effort --once --field header
    probe timeout 9s ros2 topic echo "${camera_depth:-/camera/depth/image_raw}" sensor_msgs/msg/Image --qos-reliability best_effort --once --field header
    for topic in /dobot_hardware_identity /dobot_pose_raw /dobot_TCP /dobot_joint_states /joint_states /dobot_alarms; do
        probe timeout 9s ros2 topic echo "$topic" --once
    done
    probe journalctl --user -u "$service" -n 35 --no-pager
    return "$result"
}

record_case() {
    local trial="${1:-}" run="${2:-}" evidence
    case "$trial" in left|right|up|down|diagonal|centered|target-loss|camera-loss|stop) ;; *) fail 'Unknown acceptance case' ;; esac
    [[ "$run" =~ ^[a-f0-9]{32}$ ]] || fail 'Supply the Run ID shown by Auto Center'
    mkdir -p "$state_dir/evidence"
    evidence="$state_dir/evidence/$trial-$run.jsonl"
    journalctl --user -u "$service" -b --no-pager -o cat | python3 -c '
import json
import sys
from pathlib import Path

events = []
decoder = json.JSONDecoder()
for line in sys.stdin:
    _, marker, data = line.partition("[AUTO_CENTER_EVIDENCE] ")
    if marker:
        try:
            event, _ = decoder.raw_decode(data)
        except ValueError:
            print("A journal evidence line was incomplete", file=sys.stderr)
            continue
        if event["run_id"] == sys.argv[1]:
            events.append(event)
if not events:
    sys.exit("No runtime evidence for this Run ID")
path = Path(sys.argv[2])
path.write_text("".join(json.dumps(event) + "\n" for event in events))
print(path)
if not any(event["event"] == "finished" for event in events):
    sys.exit("Partial runtime evidence only: no terminal event")
' "$run" "$evidence"
}

install_release() {
    [[ "${1:-}" == --station-idle-confirmed ]] || fail 'Confirm the physical station is idle with --station-idle-confirmed'
    local loaded release
    loaded=$(systemctl --user show "$service" -p LoadState --value) || {
        [[ "$loaded" == not-found ]] || fail 'Run as the station user on the Jetson Host'
    }
    release=$(build_release)
    if [[ "$loaded" == not-found ]]; then
        local unit="$HOME/.config/systemd/user/$service"
        mkdir -p "$(dirname "$unit")"
        (set -o noclobber; python3 -c '
import sys
from pathlib import Path
print(Path(sys.argv[1]).read_text().replace("/home/jetson/arm_magician_ws", sys.argv[2]), end="")
' "$workspace/systemd/$service" "$workspace" >"$unit")
        systemctl --user daemon-reload
    fi
    deploy_release --station-idle-confirmed "$release" "${2:-}"
    systemctl --user enable "$service"
}

case "${1:-}" in
    install) shift; install_release "$@" ;;
    build) build_release ;;
    deploy) shift; deploy_release "$@" ;;
    inspect) inspect_runtime ;;
    record) shift; record_case "$@" ;;
    *) fail 'Usage: bash scripts/auto_center_host.sh {install --station-idle-confirmed [APPROVED_WORKSPACE_YAML]|build|deploy --station-idle-confirmed RELEASE [APPROVED_WORKSPACE_YAML]|inspect|record CASE RUN_ID}' ;;
esac
