#!/bin/bash
# AGX Orin (control unit) startup: SLAM Toolbox + Wi-Fi heat-map
# overlay + RViz against the real car. Odometry runs ON THE PI (the
# motor driver publishes it from measured wheel speeds, with the
# odom -> base_link TF). The old Gazebo sim mode lived in the removed
# AgenticROS packages and is gone with them.
# Usage: ./start_picar_jetson.sh [--molmo]
#   --molmo   also start the Molmo 3 grounding node (semantic layer;
#             see README "Semantic layer"). Needs the camera stream
#             running on the Pi and ~/venvs/molmo set up (the node
#             script creates it on first run).
#
# Workspace path is derived from this script's location -- an earlier
# version hardcoded an ~/.openclaw/workspace path that only existed on
# one machine.
set -e

WITH_MOLMO=0
for arg in "$@"; do
    case "$arg" in
        --molmo) WITH_MOLMO=1 ;;
        real) ;;  # accepted for symmetry with start_picar_pi.sh; no-op
        *) echo "Unknown argument: $arg (usage: $0 [--molmo])" >&2; exit 2 ;;
    esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

source /opt/ros/jazzy/setup.bash
if [ ! -f "$SCRIPT_DIR/install/setup.bash" ]; then
    echo "Workspace not built. Run: colcon build --symlink-install" >&2
    exit 1
fi
source "$SCRIPT_DIR/install/setup.bash"
export ROS_DOMAIN_ID="${ROS_DOMAIN_ID:-42}"

SLAM_PARAMS="$(ros2 pkg prefix picar4wd_driver)/share/picar4wd_driver/config/slam_toolbox.yaml"

PIDS=()
cleanup() {
    echo "Stopping..."
    for pid in "${PIDS[@]:-}"; do kill "$pid" 2>/dev/null || true; done
}
trap cleanup INT TERM EXIT

echo "=== PiCar Orin startup (domain $ROS_DOMAIN_ID) ==="

    # No cmd_vel relay: teleop/Nav2 publish /cmd_vel here, the Pi's
    # motor driver subscribes /cmd_vel, and DDS connects them directly
    # on the shared domain.
    echo "[1/4] (no cmd_vel relay needed -- DDS connects /cmd_vel directly)"

    echo "[2/4] SLAM Toolbox (params: $SLAM_PARAMS)"
    ros2 run slam_toolbox async_slam_toolbox_node --ros-args \
        --params-file "$SLAM_PARAMS" -p use_sim_time:=false &
    PIDS+=($!)
    sleep 3
    ros2 lifecycle set /slam_toolbox configure || true
    ros2 lifecycle set /slam_toolbox activate || true

    echo "[3/4] Wi-Fi heat-map overlay (positions from /odom)"
    ros2 run picar4wd_driver wifi_map_overlay_node &
    PIDS+=($!)

    if [ "$WITH_MOLMO" = "1" ]; then
        echo "[+] Molmo 3 grounding node (semantic layer, background)"
        "$SCRIPT_DIR/scripts/run_molmo.sh" &
        PIDS+=($!)
    fi

    echo "[4/4] RViz (foreground; close it or Ctrl+C to stop everything)"
    RVIZ_CFG="$(ros2 pkg prefix picar4wd_driver)/share/picar4wd_driver/config/picar_view.rviz"
    if [ -f "$RVIZ_CFG" ]; then
        ros2 run rviz2 rviz2 -d "$RVIZ_CFG"
    else
        ros2 run rviz2 rviz2
    fi


