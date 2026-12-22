# ✋ JARVIS AIRCONTROL
### Touchless Hand-Gesture Desktop Control Subsystem

JARVIS AirControl is a low-latency, privacy-conscious, locally processed touchless PC-control subsystem integrated into the Mark LVII desktop assistant. It allows full operation of Windows using natural hand gestures in front of your laptop webcam, working alongside voice commands, keyboard shortcuts, and mouse automation.

---

## 1. System Requirements

- **Operating System**: Windows 10 / 11 (64-bit x86_64)
- **Verified Python**: Python 3.13 (tested with Python 3.13.14 64-bit via `py -3.13`)
- **Webcam**: Built-in laptop webcam or USB webcam (640×480 @ 30 FPS recommended)
- **Computer Vision Engine**: Google MediaPipe 1.2.3 (LiteRT / TensorFlow Lite XNNPACK CPU delegate)
- **Actuation**: Native PyAutoGUI logical coordinates & `core.screenact`
- **User Interface**: PyQt6 Fusion glass HUD overlays and live visualizers

---

## 2. Dependencies & Model Asset

### Isolated Requirements (`requirements-gesture.txt`)
AirControl is an **optional** dependency layer. The base JARVIS application starts and operates normally even if MediaPipe is not installed.
```txt
absl-py>=2.3
matplotlib>=3.8
mediapipe>=1.2.3
```
*Note: OpenCV (`opencv-python`), NumPy, and PyAutoGUI are already part of base JARVIS.*

### Official Google MediaPipe Model Asset
- **Asset Bundle**: Google MediaPipe Hand Landmarker (`hand_landmarker.task`, float16)
- **Source URL**: `https://storage.googleapis.com/mediapipe-models/hand_landmarker/hand_landmarker/float16/latest/hand_landmarker.task`
- **Target Location**: `assets/models/hand_landmarker.task`
- **File Size**: Exactly 7,819,105 bytes (~7.8 MB)
- **Downloader Script**: `assets/models/download_model.py` (idempotent, atomic download)

---

## 3. Installation & Setup

### One-Click Windows Batch Installer
Double-click or run from command prompt:
```bat
install_aircontrol.bat
```

### Manual Installation
Using the exact Python 3.13 interpreter:
```bash
py -3.13 -m pip install -r requirements-gesture.txt
py -3.13 assets/models/download_model.py
py -3.13 -m unittest tests/test_aircontrol.py
```

---

## 4. How to Activate AirControl

### Method 1: Voice Commands
Speak to JARVIS naturally:
- *"Jarvis, enable AirControl."*
- *"Jarvis, activate hand control."*
- *"Jarvis, pause hand control."*
- *"Jarvis, resume hand control."*
- *"Jarvis, disable hand control."*
- *"Jarvis, set AirControl preset to precise."* (or *"fast"*, *"balanced"*)
- *"Jarvis, check AirControl diagnostics."*
- *"Jarvis, increase cursor sensitivity."*
- *"Jarvis, show hand tracking preview."*

### Method 2: Graphical User Interface
1. In the JARVIS HUD, click the **⚙ (Gear)** icon on the top header to open the quick drawer.
2. Click **✋ AIRCONTROL**.
3. The glass AirControl panel appears in the center of the HUD.
4. Select your preferred profile preset (**Balanced**, **Precise**, or **Fast**).
5. Click **▶ ACTIVATE AIRCONTROL**.

### Method 3: Global Hotkey
- **Emergency Stop / Quick Toggle**: Press `Ctrl + Alt + G` anywhere on Windows.

---

## 5. Gesture Vocabulary & Desktop Mapping (AirControl 1.1)

| Gesture | Pose / Landmarks | Action Triggered | Behavior & Safeguards |
|---|---|---|---|
| **A: Pointing** | Index finger extended (#8), others relaxed/curled | **Moves Cursor** | Cursor smoothly tracks index fingertip with adaptive One Euro tremor filtering. Invariant to 3D hand pitch/yaw/roll. |
| **B: Left Pinch** | Thumb tip (#4) & Index tip (#8) touch (< 0.06 hand scale) | **Left Click** | Release within 350 ms triggers single left-click. Multi-frame candidate buffer suppresses noise glitches. |
| **C: Pinch & Hold** | Hold thumb-index pinch for > 350 ms | **Drag & Drop** | Triggers `mouseDown('left')`. Move hand to drag. Opening fingers triggers `mouseUp('left')`. 200 ms post-drag cooldown prevents phantom clicks. |
| **D: Right Pinch** | Thumb tip (#4) & Middle tip (#12) touch | **Right Click** | Disambiguated from left pinch with 1.35x separation ratio. Release triggers right-click. |
| **E: Two-Finger Scroll** | Index (#8) & Middle (#12) extended together | **Vertical Scroll** | Moving hand up scrolls up; moving hand down scrolls down. Direction hysteresis eliminates drift. |
| **F: Open Palm** | All 5 fingers extended, palm facing camera for > 800 ms | **Pause / Freeze** | Freezes tracking and enters `PAUSED` state. Resumable via voice, GUI, or hotkey. |

---

## 5.1 Operational Profiles (AirControl 1.1)

AirControl 1.1 features 3 tuned tracking presets accessible via voice, UI, or config:
- **Precise**: High tremor suppression (mincutoff=0.4 Hz, beta=0.005, deadzone=4.0 px, 2 confirm frames). Ideal for small button targets, checkboxes, and spreadsheet navigation.
- **Balanced (Default)**: Optimal responsiveness and low latency (mincutoff=0.8 Hz, beta=0.015, deadzone=2.5 px). Everyday desktop control.
- **Fast**: Minimal latency, rapid flicking (mincutoff=1.5 Hz, beta=0.040, deadzone=1.0 px, 1 confirm frame). Fast-paced navigation and presentation control.

---

## 6. Safety, Privacy & Security Guarantees

1. **Camera Remains Closed by Default**: The webcam is opened *only* after explicit user activation. When disabled or stopped, the camera handle is immediately closed and released.
2. **100% Local Inference**: All computer-vision inference executes strictly on your local CPU via LiteRT XNNPACK. **No video frames or images are ever transmitted to any external server or API.**
3. **No Frame Recording**: Video frames are processed in-memory and discarded. Zero webcam frames are written to disk.
4. **Mouse-Up Invariant**: If hand tracking is lost, if AirControl is paused or stopped, if an exception occurs, or when JARVIS exits, any depressed mouse button is immediately released via `pyautogui.mouseUp(button='left')`.
5. **PyAutoGUI Failsafe**: Preserved at all times (`pyautogui.FAILSAFE = True`). Slamming the cursor into the top-left monitor corner instantly halts all input automation.
6. **HUD Click Protection**: Uses `core.screenact._lands_on_self(x, y)` to prevent accidental clicks from injecting into the assistant's own window controls.
7. **No Destruction via Gesture**: Gestures control only standard mouse input (point, click, drag, scroll). System shutdown, reboot, terminal commands, or file deletion cannot be authorized by gestures.

---

## 7. Smoothing & Calibration

### Adaptive One Euro Filter
AirControl utilizes the Casiez One Euro Filter algorithm:
- **Low-speed aiming**: Cutoff frequency drops dynamically to ~0.8 Hz, suppressing involuntary human finger tremor for effortless targeting of small browser tabs and buttons.
- **High-speed movement**: Cutoff frequency scales with velocity, ensuring sub-10 ms input response without perceived latency or sluggishness.
- **Deadzone**: A configurable 2.5-pixel deadzone eliminates micro-movements when resting in place.

### Active Region Mapping
Webcam field-of-view is mapped via a sub-region (default $[0.15, 0.15, 0.85, 0.85]$). This ensures you can comfortably reach all four corners of your desktop screen without stretching your arm outside the camera frame.
You can adjust sensitivity or recalibrate anytime via the AirControl GUI panel.

---

## 8. Troubleshooting & Common Questions

**Q: The camera fails to open with "Could not open camera at index 0".**
- Check if another application (Zoom, Teams, Discord, or browser) is currently holding the webcam.
- In the AirControl GUI panel, change the **Camera Device** dropdown from Camera 0 to Camera 1.

**Q: "MediaPipe is not installed" message appears.**
- Run: `py -3.13 -m pip install -r requirements-gesture.txt`. Ensure you use the same Python interpreter that runs JARVIS.

**Q: How do I immediately freeze or stop the cursor if it behaves erratically?**
- Press `Ctrl + Alt + G` on your keyboard, or slam your physical mouse into the top-left corner of the screen.

**Q: How do I uninstall or remove AirControl without affecting JARVIS?**
- Simply delete `actions/gesture_control.py` and `core/gesture_*.py`. Base JARVIS will continue running as before.

---

## 9. Architecture Summary

```
Mark-LVII-main/
├── core/
│   ├── gesture_config.py      # Dataclass, calibration bounds, config persistence
│   ├── hand_tracker.py        # OpenCV CAP_DSHOW + MediaPipe Tasks HandLandmarker
│   ├── gesture_recognizer.py  # 6-gesture state machine with scale normalization & hysteresis
│   ├── gesture_mapper.py      # One Euro Filter, active region mapping, clamping
│   └── gesture_controller.py  # Background worker thread, safety boundary, singleton
├── actions/
│   └── gesture_control.py     # Auto-discovered voice tool (enable, disable, pause, sensitivity)
├── gui/
│   └── aircontrol_overlay.py  # Native PyQt6 glass overlay, controls, status badge, preview
├── assets/models/
│   ├── download_model.py      # Official model bundle downloader
│   └── hand_landmarker.task   # Google Hand Landmarker model asset (7.8 MB)
├── tests/
│   └── test_aircontrol.py     # 20 automated unit & safety tests
├── requirements-gesture.txt   # Optional isolated dependencies
└── install_aircontrol.bat     # Windows batch installer & verification script
```
