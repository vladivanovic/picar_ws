#!/bin/bash
# Download (first run) and run the Molmo 3 grounding model on the AGX Orin.
#
#   scripts/run_molmo.sh --image frame.jpg --prompt "the red mug"   # spike
#   scripts/run_molmo.sh                                            # ROS node
#
# Everything runs inside a dedicated venv (~/venvs/molmo, created on
# first run with --system-site-packages so it inherits the JetPack
# system torch). The SO-101 arm env (~/venvs/lerobot07) is never
# touched, and no vLLM is required.
set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV="${MOLMO_VENV:-$HOME/venvs/molmo}"
MODEL_ID="${MOLMO_MODEL:-allenai/Molmo3-4B}"

if [ ! -x "$VENV/bin/python" ]; then
    echo "Creating venv at $VENV (system-site-packages: inherits JetPack torch)..."
    python3 -m venv --system-site-packages "$VENV"
    "$VENV/bin/pip" install -q -r "$SCRIPT_DIR/../requirements.txt"
fi

# Download the weights once (~10 GB bf16); later runs hit the HF cache.
"$VENV/bin/python" - "$MODEL_ID" <<'PY'
import sys
from huggingface_hub import snapshot_download
print(f"Ensuring {sys.argv[1]} is downloaded...")
snapshot_download(sys.argv[1])
print("Model ready.")
PY

# ROS mode needs the ROS environment for rclpy; spike mode does not.
if [ -f /opt/ros/jazzy/setup.bash ]; then
    set +u; source /opt/ros/jazzy/setup.bash; set -u
fi
if [ -f "$SCRIPT_DIR/../install/setup.bash" ]; then
    set +u; source "$SCRIPT_DIR/../install/setup.bash"; set -u
fi
export ROS_DOMAIN_ID="${ROS_DOMAIN_ID:-42}"

exec "$VENV/bin/python" "$SCRIPT_DIR/molmo_grounding.py" "$@"
