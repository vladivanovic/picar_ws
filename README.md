# PiCar Robot Car

A distributed ROS 2 robot: a **Raspberry Pi** on the car runs the hardware
(motors, RPLidar), and an **NVIDIA AGX Orin** runs SLAM, monitoring and
higher-level logic. Both machines talk over Wi-Fi on a shared ROS domain.

> **Status note:** updated 2026-11-14 with the unbreak-real-robot fixes:
> single /cmd_vel scheme, motor watchdog, odometry TF, installed Wi-Fi
> nodes. Wi-Fi heat-mapping is functional but experimental; Nav2 params
> are provided but Nav2 is not launched by the standard scripts yet.

## Hardware

| Part | Notes |
|---|---|
| SunFounder PiCar-4WD | Raspberry Pi + PiCar-4WD HAT |
| Wheel speed sensors | Two 20-slot discs on the rear wheels (SunFounder library: GPIO 25 left, GPIO 4 right), unsigned cm/s |
| RPLidar A1 | Connected to the Pi by USB (serial). **Powered from its own 5 V supply**, separate from the Pi rail — see "LiDAR power" below |
| NVIDIA AGX Orin | Control unit, on the same LAN/subnet as the Pi |
| Network | Both machines on the same Wi-Fi network and subnet |

## Software prerequisites

Both machines:

- Ubuntu 24.04 with **ROS 2 Jazzy**
- This workspace built with colcon (below)

Raspberry Pi only:

- SunFounder's `picar-4wd` Python library installed
  (https://github.com/sunfounder-robotics/picar-4wd)
- `rplidar_ros` (e.g. `ros-jazzy-rplidar-ros`)
- Your user in the `dialout` and `gpio` groups (one-time setup, below)

AGX Orin only:

- `slam_toolbox` (`ros-jazzy-slam-toolbox`)
- `rviz2`
- Nav2, for autonomous driving (**not installed by default** — fix:
  `sudo apt install ros-jazzy-navigation2 ros-jazzy-nav2-bringup`)
- Frontier exploration (**not installed by default** — fix: clone
  `robo-friends/m-explore-ros2` into `src/` and rebuild; it is a
  source build on Jazzy, not an apt package)
- For the Molmo semantic layer: a dedicated Python venv (below).
  Verified on this Orin (2026-12-07): JetPack 7.2.2 / L4T R39.2.2,
  system torch 2.14.1+cu132, `image_transport` + `vision_msgs`
  installed, 440 GB free disk. There is **no vLLM on this machine**
  (an old venv was lost) — the semantic layer is designed around
  plain transformers inference and does not need it.

## One-time setup

### Both machines

```bash
cd ~
git clone git@github.com:vladivanovic/Picar_ws.git picar_ws
cd picar_ws
rosdep install --from-paths src --ignore-src -r -y   # installs declared ROS deps
colcon build --symlink-install
source install/setup.bash
export ROS_DOMAIN_ID=42        # must match on both machines; add to ~/.bashrc
```

### Raspberry Pi — serial device and permissions

The lidar is expected at `/dev/rplidar`. Create that stable name once with a
udev rule (this also survives USB port changes and `ttyUSB` numbering swaps):

```bash
# /etc/udev/rules.d/99-rplidar.rules
# SUBSYSTEM=="tty", ATTRS{idVendor}=="10c4", ATTRS{idProduct}=="ea60", SYMLINK+="rplidar", MODE="0660", GROUP="dialout"
sudo cp udev/99-rplidar.rules /etc/udev/rules.d/
sudo udevadm control --reload-rules && sudo udevadm trigger
sudo usermod -aG dialout,gpio $USER   # then log out/in
```

(Verify the vendor/product IDs with `lsusb` — 10c4:ea60 is the CP210x bridge
on the A1's adapter board.) No `chmod` on `/dev/mem` or the serial port is
needed or wanted at runtime.

## LiDAR power — read this before debugging "lidar issues"

The RPLidar is powered from a **separate 5 V supply** (e.g. the second port of
the power bank; Pi on port 1, LiDAR on port 2), *not* from the Pi's USB/5 V
rail. On shared power, motor-start current dips reset the lidar's USB bridge
and the scan drops out — this presented for a long time as a software problem.

Split-cable rules:

- Data (D+/D−) and **ground** go to the Pi. Ground must be common.
- 5 V comes **only** from the separate supply. Do **not** connect the Pi-side
  USB 5 V (VBUS) wire — two 5 V sources must never be tied together, and the
  Pi's port must not back-power the lidar.

## Running the real robot

### 1. On the Raspberry Pi

```bash
cd ~/picar_ws && source install/setup.bash
./start_picar_pi.sh real
# equivalent to: ros2 launch picar4wd_driver picar_bringup.launch.py
```

### 2. On the AGX Orin

```bash
cd ~/picar_ws && source install/setup.bash
./start_picar_jetson.sh real
```

This starts SLAM Toolbox, the Wi-Fi heat-map overlay and RViz. Odometry runs on the Pi (in its bringup). No cmd_vel relay is needed: /cmd_vel is the same topic on both machines and DDS connects them directly.

### 3. Verify, in this order (first run, and after any change)

Don't skip the ladder — each step proves the next one can work:

```bash
ros2 topic hz /scan                 # steady rate, no dropouts when motors start
ros2 run tf2_tools view_frames      # map → odom → base_link → lidar_link, one tree
ros2 topic echo /odom               # values respond to cmd_vel (dead-reckoned, see note)
ros2 run teleop_twist_keyboard teleop_twist_keyboard   # drive slowly, low speed first
```

> Odometry comes from the car's rear wheel-speed sensors (see
> "Skid steering and odometry" below) — measured, but skid-steer yaw is
> approximate until calibrated.

**Safety:** the motor driver stops the car if no `cmd_vel` arrives for
0.5 s (watchdog). Even so: test on blocks / wheels up first, keep speeds low
for first runs, and keep a hand on the power switch.

### 4. Drive it

Teleop publishes `/cmd_vel`; the Orin relay forwards it to the car.
Alternatively, one-shot commands from any sourced terminal:

```bash
ros2 topic pub /cmd_vel geometry_msgs/msg/Twist '{linear: {x: 0.2}, angular: {z: 0.0}}' -r 10
```

Stop by ending the publisher — the watchdog stops the car within 0.5 s.

### 5. Save a map (SLAM Toolbox)

```bash
mkdir -p ~/picar_ws/maps
ros2 run nav2_map_server map_saver_cli -f ~/picar_ws/maps/my_house
```

## Running the Pi on a Raspberry Pi 3B

The Pi in this project is a 3B (1 GB RAM). That is enough for the motor
driver + lidar + odometry + RSSI nodes, as long as nothing heavier runs
there (SLAM, Nav2, RViz and recording all belong on the Orin). The things
that actually make it reliable:

- **Power:** a real 5.1 V / 2.5 A supply on a short, thick micro-USB cable
  (voltage drop in thin cables is the 3B's #1 fault), lidar on its own
  rail as above. Check with `vcgencmd get_throttled` — it must read
  `0x0` after a hard run; anything else means under-voltage/throttling
  has happened since boot.
- **Headless and thin:** server/lite OS, no desktop, `gpu_mem=16`,
  disable snapd/bluetooth/avahi if unused.
- **zram swap** (≈512 MB, lz4) instead of swap on the microSD card.
- **Wi-Fi power-save OFF, permanently** (NetworkManager
  `wifi.powersave=2`) — power-save causes 100–900 ms latency spikes that
  look exactly like DDS dropouts. The 3B is 2.4 GHz-only, so keep the
  antenna unobstructed and RSSI better than about −70 dBm.
- **Supervise it:** one systemd unit for the bringup
  (`Restart=on-failure`, started after `network-online.target`, with
  `ROS_DOMAIN_ID=42` in the unit's environment), the BCM hardware
  watchdog enabled, journald capped, and a cloned spare microSD card.
  Use a high-endurance card — SD wear and power-pull corruption are the
  other two classic Pi-on-a-robot deaths.
- Check time sync (chrony) before bringup: TF/SLAM across two machines
  hates a Pi clock that is still unsynced.

## Skid steering and odometry

This car steers like a tank: all four wheels are driven, and turns are a
speed difference between the sides, with the tyres scrubbing. Two
consequences are baked into the code:

1. **Odometry is measured, not commanded.** The motor driver reads both
   rear wheel-speed sensors and publishes `/odom` + the
   `odom -> base_link` TF itself. (The sensors report *unsigned* speed —
   direction comes from the power the driver is applying — and a second
   process reading the same GPIO caused more trouble than it solved.
   The old command-integrating `odom_node` remains in the package as a
   fallback only; never run both.)
2. **Yaw needs an effective track width.** Differential kinematics with
   the geometric 0.14 m track systematically *over-reports* rotation,
   because scrub eats some of every turn. Fed to SLAM uncorrected, that
   is the classic "the map smears/rotates on every turn" failure. The
   motor driver therefore takes `effective_track_width` (bringup
   parameter), expected to end up larger than 0.14 m.

**Calibrate it (10 minutes, once):**

1. Mark the car's heading on the floor (tape cross). Zero odom
   (restart bringup).
2. Command a slow in-place rotation through exactly 5 full turns
   (1800 deg) by eye against the tape, or drive it back to the tape mark.
3. Read the odom yaw: `ros2 topic echo /odom` (convert orientation to yaw)
   or watch the heading in RViz.
4. `effective_track_width_new = effective_track_width_old x (odom_yaw / actual_yaw)`
   — if odom claimed 2000 deg for a real 1800 deg turn, multiply by 1.11.
5. Put the result in `picar_bringup.launch.py` and rebuild. Repeat once;
   it converges fast.

Do the same sanity check for distance (`speed_scale` parameter): drive a
tape-measured 2 m straight line and compare `/odom` x. The SunFounder
library hardcodes a 3.3 cm wheel radius; `speed_scale` absorbs the error.

Even calibrated, treat yaw odometry as the weak channel: the published
covariance says so, and SLAM Toolbox's scan matching is the authority in
turns. Drive mapping runs with gentle, slower turns where you can — skid
scrub is much worse in fast in-place spins.

### Who wins: lidar vs wheels, and the re-entering-a-room problem

Trust is ranked deliberately, in `config/slam_toolbox.yaml` + the odom
covariances:

1. **Lidar scan matching is the authority** on where the car is.
2. **Wheel odometry is only a short-term prediction** between scans —
   forward distance is decent; yaw from the speed sensors is the weak
   channel (skid-steer scrub), so its published yaw covariance is large
   and the scan matcher's penalties for disagreeing with the odom
   prediction are set *below* upstream defaults (`distance_variance_penalty`
   0.3, `angle_variance_penalty` 0.25, search space widened to 0.8 m).
   It is not zero trust: in a featureless corridor the lidar has almost
   nothing to lock onto, and there odometry has to carry the car.

**Re-entering a room and getting a second, shifted copy of it** is a
loop-closure failure: the car's drift since it last saw the room was
larger than the distance loop closure searched, or too large for the
local scan search window, so the scan was drawn in as new territory
instead of snapping onto the existing plan. Defences now in place:
loop closure searches out to **6 m** (was 3 m), the graph gets nodes
every 0.1 m / 0.05 rad so matches get many chances, and the reduced
yaw drift from calibrated wheel odometry (above) keeps the error
inside what loop closure can correct. Match-quality gates were left at
upstream values on purpose — relaxing them risks *false* loop
closures, which bend a good map.

The hard guarantee is the survey pass: in SLAM **localisation mode**
against a saved map, the map is frozen. Re-entering a room then cannot
redraw anything — worst case the car is briefly unsure where it is
until the scans re-match.

## Semantic layer — Molmo 3 find-an-object (experimental, Orin-side)

A vision-language layer on top of the geometric stack: lidar +
slam_toolbox keep the honest geometry; **Molmo 3** (Ai2, open weights,
`allenai/Molmo3-4B`) answers "what am I looking at" by pointing at an
object named in plain language — no training, no class list. Zero-shot
text prompting is the interface: send a description, get pixel points
back, or an empty result when the model can't find it in the frame.

Pipeline: the Pi streams `sensor_msgs/CompressedImage` (MJPEG — raw
frames would swamp its 2.4 GHz Wi-Fi) → the grounding node on the Orin
answers queries from `/molmo/query` (std_msgs/String) on
`/molmo/detections` (vision_msgs/Detection2DArray, pointed pixel in
`bbox.center`) → a mission node (not yet built) fuses the bearing with
the **lidar** range (never Molmo's monocular depth guess, which is
coarse), converts to a map-frame goal, and sends it via the Nav2
`NavigateToPose` action.

Mission semantics: an empty detection result means "not in this
frame", **not** stop — exploration continues, re-querying as the car
moves, until a find is confirmed. Confirmation is two-stage by
design: spot from afar, drive closer, re-query before committing.

```bash
# One-time: creates ~/venvs/molmo (--system-site-packages, inherits
# the JetPack torch) and installs requirements.txt. Never install
# these into the SO-101 arm env (~/venvs/lerobot07).
# First run also downloads the model (~19.5 GB) to the HF cache.
scripts/run_molmo.sh --image frame.jpg --prompt "the red mug"   # spike: still image + latency
scripts/run_molmo.sh                                            # ROS node mode
./start_picar_jetson.sh --molmo                                 # node alongside SLAM/RViz
```

Prerequisites before any of this is useful, in order: the real-car
bringup test passes, the RPi Camera is on a **fixed** mount (not the
sweeping sonar servo — sonar stays as the last-metre stop sensor for
the lidar's sub-20 cm blind spot, and a servo-mounted camera would
need open-loop bearing math), and the Pi-side camera node is
streaming reliably. The Pi's camera module model (v1/v2/v3) is still
unverified — it decides the driver stack (libcamera vs legacy).

## Repository layout

| Path | What |
|---|---|
| `src/picar4wd_driver/` | Real-hardware drivers: motor driver, odometry, sonar, Wi-Fi RSSI nodes + real-robot bringup |
| `src/picar_description/` | The PiCar URDF (single source of truth, used by real bringup and sim) |

> History: this repo used to carry a borrowed AgenticROS stack
> (`agenticros_*` packages: agent bridge, discovery, follow-me, Gazebo
> sim). It was never part of the real-robot path and was removed on
> 2026-11-30 at the owner's request; the Gazebo sim mode in
> `start_picar_jetson.sh` went with it. `picar_description` (kept) has
> its own self-contained sim launch if a sim is ever needed again.
| `start_picar_pi.sh` / `start_picar_jetson.sh` | Per-machine startup for real-robot mode |
| `udev/` | Device rules (lidar serial symlink) |

## Troubleshooting

| Symptom | Check |
|---|---|
| Motors don't respond | `ros2 topic list \| grep cmd_vel` on the Pi — the motor driver, the relay output and teleop must all be the **same** topic (`/cmd_vel`). Then `ros2 topic echo` it while driving. |
| `/scan` missing or intermittent | Power first: is the lidar on its own supply? Then `ls -l /dev/rplidar`, `lsusb`, and `ros2 topic hz /scan` while starting the motors — dropouts under motor load = power, not software. |
| SLAM not building / TF errors | `view_frames` — if `odom → base_link` is missing, SLAM has no pose; check the odometry node is running on the Pi. |
| Nodes can't see each other | Same `ROS_DOMAIN_ID` (42) exported on **both** machines, same subnet, `ping` each way. |
| No Wi-Fi markers in RViz | Check the overlay node is running (`start_picar_jetson.sh` starts it) and that `/wifi/heatmap_markers` is publishing; markers are stamped in the `odom` frame. |
| colcon errors: packages found twice | A leftover nested `picar_ws/` clone on disk is being discovered as a second copy. Fix: `touch picar_ws/COLCON_IGNORE` (permanent, deletes nothing), or build with `--base-paths src`. |

## Work in progress

- Wi-Fi RSSI heat-map overlay (nodes exist in `picar4wd_driver`; position
  stamping and RViz marker handling are being reworked)
- Nav2 autonomous navigation (valid Jazzy parameter file in
  `config/nav2_params.yaml`, but Nav2 itself is not installed on the
  Orin yet and no launch file starts it; teleop + SLAM mapping work today)
