# JARVIS AIRCONTROL: Technical Design & Architecture Plan

JARVIS AirControl integrates a touchless hand-gesture desktop control subsystem into the Mark LVII assistant. This document details the technical design, module contracts, thread model, gesture vocabulary, coordinate mapping, safety guarantees, and verification suite.

---

## 1. System Architecture & Thread Model

```mermaid
flowchart TD
    subgraph Qt Main Thread
        HUD[JARVIS HUD / MainWindow]
        AirControlUI[AirControl Panel & Preview Widget]
        JarvisUI[JarvisUI Facade / Signals]
    end

    subgraph Background Worker Thread [AirControl Worker]
        Tracker[HandTracker: OpenCV + MediaPipe]
        Recognizer[GestureRecognizer: State Machine]
        Mapper[GestureMapper: Calibration & Smoothing]
        Controller[GestureController: Lifecycle & Safety]
    end

    subgraph Desktop & OS Input Layer
        ScreenAct[core.screenact / pyautogui]
        OSCursor[Windows Cursor & Mouse Event Queue]
    end

    subgraph Voice & Tool Layer
        ActionLoader[core.action_loader]
        GestureAction[actions.gesture_control]
        GeminiLive[Gemini Live Session]
    end

    GeminiLive --> GestureAction
    ActionLoader --> GestureAction
    GestureAction --> Controller
    AirControlUI --> Controller

    Controller --> Tracker
    Tracker --> Recognizer
    Recognizer --> Mapper
    Mapper --> Controller
    Controller --> ScreenAct
    ScreenAct --> OSCursor

    Controller -.->|PyQt Signals| JarvisUI
    JarvisUI -.-> AirControlUI
```

### Thread Safety Principles (from `AGENTS.md`)
1. **Never touch Qt widgets from worker threads**:
   - Hand tracking, OpenCV frame capture, MediaPipe inference, and gesture recognition run entirely in a dedicated background worker thread (`AirControlWorker`).
   - The worker thread communicates with the Qt GUI exclusively through Qt signals (`pyqtSignal`) defined on `MainWindow` and surfaced on `JarvisUI`.
2. **Never block the Gemini Live event loop**:
   - Voice commands dispatched to `actions/gesture_control.py` execute asynchronously or trigger thread-safe worker state transitions, returning an immediate spoken acknowledgement in < 100 ms.
3. **Camera isolation**:
   - Camera hardware is opened *only* when AirControl is explicitly activated.
   - Immediate release on stop, pause, error, window close, or process exit.

---

## 2. Core Modules & Responsibilities

| Module | Location | Responsibility |
|---|---|---|
| `core/gesture_config.py` | `core/` | Configuration dataclass, schema validation, persistence via `memory.config_manager`. |
| `core/hand_tracker.py` | `core/` | Camera acquisition via OpenCV (`cv2.CAP_DSHOW`), MediaPipe Hand Landmarker initialization, landmark extraction, fallback if uninstalled. |
| `core/gesture_recognizer.py` | `core/` | Gesture classification state machine: pointing, left pinch, drag hold, right pinch, two-finger scroll, open palm pause. Normalization relative to hand scale. |
| `core/gesture_mapper.py` | `core/` | Coordinate transformation, camera mirroring, active region mapping, One Euro / EMA adaptive velocity smoothing, boundary clamping. |
| `core/gesture_controller.py` | `core/` | AirControl lifecycle, worker thread, emergency stop hotkey, failsafe handling, mouse release guarantees, signal routing. |
| `actions/gesture_control.py` | `actions/` | Voice tool auto-discovered by `core.action_loader`: activate, disable, pause, resume, calibrate, sensitivity, preview. |
| `gui/aircontrol_overlay.py` | `gui/` | Native PyQt6 AirControl control panel & optional hand tracking visualizer, styled using `gui.theme.C` and `gui.style`. |
| `requirements-gesture.txt` | Root | Optional dependency: `mediapipe>=1.2.3`. Base JARVIS stays completely functional without it. |
| `install_aircontrol.bat` | Root | Windows one-click installation script: checks Python 3.13, installs mediapipe, downloads official model bundle. |

---

## 3. Gesture Vocabulary & State Machine

```mermaid
stateDiagram-v2
    [*] --> Idle: AirControl Started
    Idle --> Tracking: Hand Detected in Frame
    Tracking --> Idle: Hand Lost (Release Mouse)

    state Tracking {
        [*] --> Pointing
        Pointing --> LeftPinchPending: Thumb-Index Dist < EnterThreshold
        LeftPinchPending --> Pointing: Released < DragHoldMs -> Click (Left)
        LeftPinchPending --> Dragging: Held >= DragHoldMs -> MouseDown (Left)
        Dragging --> Pointing: Pinch Released -> MouseUp (Left)

        Pointing --> RightPinch: Thumb-Middle Dist < EnterThreshold
        RightPinch --> Pointing: Pinch Released -> Click (Right)

        Pointing --> Scrolling: Index + Middle Extended & Vertical Motion
        Scrolling --> Pointing: Fingers Closed or Stationary

        Pointing --> Paused: Open Palm Held >= 800ms
        Paused --> Pointing: User Resumes (Voice / GUI / Hotkey)
    }
```

### Hand-Scale Normalization
Instead of raw pixel distances (which vary wildly as the user moves closer or further from the webcam), all gesture distance thresholds are normalized:
$$\text{HandScale} = \|\mathbf{P}_{\text{wrist}} - \mathbf{P}_{\text{middle\_mcp}}\|$$
$$\text{NormalizedDist}(\mathbf{P}_i, \mathbf{P}_j) = \frac{\|\mathbf{P}_i - \mathbf{P}_j\|}{\text{HandScale}}$$

### Core Gestures
1. **Gesture A: Index Finger Pointing**
   - Landmark 8 (Index tip) guides cursor.
   - Validated: index extended, other fingers folded or neutral.
2. **Gesture B: Thumb & Index Pinch (Left-Click)**
   - Landmarks 4 (Thumb tip) and 8 (Index tip).
   - `NormalizedDist(4, 8) < pinch_enter_threshold` (e.g. 0.055).
   - Released within `drag_hold_ms` (350 ms) -> triggers single left-click.
   - Hysteresis: release threshold `0.075`. Cooldown `250 ms`.
3. **Gesture C: Pinch-and-Hold (Drag-and-Drop)**
   - Pinch held for $> 350\text{ ms}$ -> triggers `pyautogui.mouseDown(button='left')`.
   - Cursor movement continues with button depressed.
   - When pinch opens -> `pyautogui.mouseUp(button='left')`.
   - **Safety Invariant**: Any tracking loss or exception instantly triggers `mouseUp`.
4. **Gesture D: Thumb & Middle Pinch (Right-Click)**
   - Landmarks 4 (Thumb tip) and 12 (Middle tip).
   - Normalized distance $< 0.055$.
   - Independent of index pinch; triggers single right-click with cooldown.
5. **Gesture E: Two-Finger Scrolling**
   - Both Index (8) and Middle (12) extended; Ring and Pinky curled.
   - Tracks vertical movement of midpoint $\frac{\mathbf{P}_8 + \mathbf{P}_{12}}{2}$.
   - Vertical delta beyond deadzone produces proportional scroll ticks.
6. **Gesture F: Open-Palm Pause**
   - All 5 fingers extended, palm facing camera.
   - Dwell time: 800 ms.
   - Switches system into `PAUSED` state (freezes cursor, displays overlay status, stops mouse actuation). Resumable via voice or GUI.

---

## 4. Cursor Mapping, Smoothing & Safety

### Active Camera Region & Mirrored Mapping
Webcams are mirrored by default so moving hand right moves cursor right. The active tracking area is bounded by a configurable box (e.g. $[0.15, 0.15, 0.85, 0.85]$) so users don't need to stretch uncomfortably to reach screen edges:
$$x_{\text{norm}} = \frac{1.0 - x_{\text{cam}} - x_{\text{min}}}{x_{\text{max}} - x_{\text{min}}}$$
$$y_{\text{norm}} = \frac{y_{\text{cam}} - y_{\text{min}}}{y_{\text{max}} - y_{\text{min}}}$$

### Adaptive Velocity Smoothing (One Euro Filter)
A static exponential moving average either lags behind fast movements or jitters during slow aiming. The One Euro Filter dynamically adjusts cutoff frequency based on movement speed:
- At low speed: high filtering suppresses tremor for stable targeting and clicking.
- At high speed: low filtering provides instantaneous response with minimal latency.

### Safety Guarantees
- **Emergency Stop Hotkey**: Global hotkey (`Ctrl+Alt+G` or `Esc`) instantly disengages tracking.
- **PyAutoGUI Failsafe**: Preserved at all times (`pyautogui.FAILSAFE = True`). Slamming cursor to top-left corner aborts.
- **HUD Self-Click Prevention**: Prevents accidental clicks landing on the assistant's own interface (`core.screenact._lands_on_self`).
- **No Remote Transmission**: 100% on-device CPU/GPU processing. Zero frames sent to external APIs.

---

## 5. Verification Plan

### Automated Test Suite (`tests/test_aircontrol.py`)
1. **Unit Tests**:
   - `test_config_defaults_and_validation`: verifies all config parameters and boundaries.
   - `test_hand_scale_normalization`: tests scale invariance across multiple hand distances.
   - `test_gesture_left_click_and_cooldown`: validates single-click generation, hysteresis, and cooldown.
   - `test_drag_and_drop_transitions`: tests pinch-hold -> mouseDown -> move -> mouseUp transition.
   - `test_tracking_lost_mouse_release`: asserts that losing landmarks while dragging immediately triggers mouseUp.
   - `test_right_click_recognition`: validates thumb-middle pinch separation from index pinch.
   - `test_two_finger_scroll_direction`: verifies upward and downward scroll delta processing.
   - `test_open_palm_pause_dwell`: tests 800ms dwell activation.
   - `test_one_euro_filter_smoothing`: verifies jitter reduction at low velocity and responsiveness at high velocity.
   - `test_coordinate_mapping_and_clamping`: tests screen bounds and active region clamping.
   - `test_missing_mediapipe_graceful_handling`: confirms clean error reporting when dependencies are unavailable.

2. **Integration Tests**:
   - Mock camera video stream supplying synthetic hand frames.
   - Mock mouse backend recording actuation calls without moving physical cursor.
   - Controller lifecycle: start, stop, double-start, double-stop, error recovery.
   - Voice action dispatch through `core.action_loader`.

3. **Regression Tests**:
   - `py -3.13 -m providers._tests`: ensure all 99 baseline tests remain passing.
   - Verify `core/code_checks.py` passes all syntax and import tests.
   - Verify existing camera capture in `actions/screen_processor.py` is unaffected.
