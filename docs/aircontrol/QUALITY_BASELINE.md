# JARVIS AirControl — Quality Baseline & Problem Audit (v1.0 → v1.1)

**Date**: 2026-11-21  
**Project**: MARK LVII (57)  
**Host**: Windows 11 (64-bit AMD64)  
**Python**: 3.13.14 (64-bit, `py -3.13`)  

---

## 1. Measured System Baseline

| Metric | Measured Value | Measurement Method |
|---|---|---|
| **Python Version** | 3.13.14 | Direct interpreter probe (`sys.version`) |
| **OpenCV Version** | 4.14.0 | Direct module probe (`cv2.__version__`) |
| **NumPy Version** | 2.5.3 | Direct module probe (`np.__version__`) |
| **MediaPipe Version** | 1.2.3 | Direct module probe (`mp.__version__`) |
| **PyAutoGUI Version** | 0.9.54 | Direct module probe (`pyautogui.__version__`) |
| **Primary Display Resolution** | 1920 × 1080 | Direct query via `pyautogui.size()` |
| **Windows Display Scaling** | 125% | Measured via `GetScaleFactorForDevice(0)` |
| **MediaPipe CPU Inference Latency** | **8.99 ms** per frame (~111 FPS capacity) | Measured average over 50 frames with XNNPACK |
| **Model Asset Size** | 7,819,105 bytes | Verified `assets/models/hand_landmarker.task` |
| **Existing AirControl Tests** | 20 / 20 passing (2.02s) | `unittest tests/test_aircontrol.py` |
| **Existing Provider Tests** | 99 / 99 passing (10.0s) | `providers/_tests.py` |

---

## 2. Real-World Accuracy Failure Mode Analysis & Root Causes

### Problem 1: Scale Invalidation during Hand Pitch / Tilt (Accidental Clicks & Missed Pinches)
- **Root Cause**: The v1.0 recognizer normalized distances using a single 1D axis: `_dist_3d(wrist 0, middle_mcp 9)`.
- When the user tilts their hand towards or away from the camera, the 2D projected distance between wrist and MCP drops drastically (foreshortening).
- This artificially shrinks the calculated hand scale, doubling normalized fingertip distances and causing pinches to be missed when tilted back, or false-clicking when upright.
- **Remediation**: Implement a multi-axis palm coordinate frame using orthogonal vectors: $\text{scale} = \max(\text{dist}(0, 9), \text{dist}(0, 5), 1.2 \times \text{dist}(5, 17))$. Also leverage MediaPipe `hand_world_landmarks` (metric 3D coordinates in meters) as a scale-invariant ground truth.

### Problem 2: Finger Extension Classification Failing under Hand Rotation
- **Root Cause**: v1.0 used distance-from-wrist heuristics: `dist(tip, wrist) > dist(pip, wrist) * 1.12`.
- When the hand rotates laterally or tilts, a curled finger's tip can still be further from the wrist than its PIP joint, misclassifying a curled finger as extended.
- **Remediation**: Use joint angle dot products ($\cos(\theta) = \frac{\mathbf{v}_{\text{mcp-pip}} \cdot \mathbf{v}_{\text{pip-tip}}}{\|\mathbf{v}_1\| \|\mathbf{v}_2\|}$). Joint angles are completely invariant to 3D orientation, rotation, and distance.

### Problem 3: Pinch Overlap & Single-Frame Noise Glitches
- **Root Cause**: Instantaneous single-frame transitions into pinch candidates. Sensor noise or fast hand motion can cause a momentary dip in distance, causing erratic clicks.
- **Remediation**: Implement temporal debouncing: require 2-3 consecutive frames of candidate state confirmation before committing a click pending state, with strict mutual exclusivity between thumb-index and thumb-middle gestures.

### Problem 4: Off-Axis Camera Tilt & Non-Linear Cursor Reach
- **Root Cause**: Laptop webcams sit tilted at an angle (~105° to 115° screen opening angle). A static rectangular bounding box does not align with the trapezoidal perspective of the camera view, making bottom screen corners harder to reach than top corners.
- **Remediation**: Implement 4-corner bilinear / projective calibration mapping the user's comfortable reach quadrilateral to the 1920×1080 display rectangle.

### Problem 5: Drag Release Phantom Clicks
- **Root Cause**: Ending a drag operation occurs when fingers open. If not cleanly quarantined with a post-drag cooldown, opening fingers can momentarily trigger a click candidate.
- **Remediation**: Add a 200 ms post-drag suppression cooldown preventing any click from firing immediately after a mouse-up event.
