"""
actions/gesture_control.py — Voice-activated control for JARVIS AirControl.

Auto-discovered by core.action_loader. Exposes the TOOL dictionary and handler
for activating, stopping, pausing, resuming, and adjusting AirControl hand gestures.
"""
from __future__ import annotations

from typing import Any

from core import outcome
from core.gesture_controller import get_controller


def gesture_control(parameters: dict[str, Any], player=None, **_) -> str:
    """Voice handler for JARVIS AirControl."""
    action = str(parameters.get("action", "")).strip().lower()
    value = parameters.get("value")

    controller = get_controller()

    if player is not None:
        try:
            player.write_log(f"AIRCONTROL: Command '{action}'")
        except Exception:
            pass

    if action in ("enable", "start", "activate", "on"):
        ok, msg = controller.start()
        if not ok:
            return outcome.failed("aircontrol", msg, state=controller.current_state)
        return outcome.done("aircontrol", state="active", detail="AirControl started. Raise your index finger to control the cursor.")

    elif action in ("disable", "stop", "deactivate", "off"):
        ok, msg = controller.stop()
        if not ok:
            return outcome.failed("aircontrol", msg, state=controller.current_state)
        return outcome.done("aircontrol", state="off", detail="AirControl stopped.")

    elif action in ("pause", "freeze"):
        ok, msg = controller.pause()
        if not ok:
            return outcome.failed("aircontrol", msg, state=controller.current_state)
        return outcome.done("aircontrol", state="paused", detail="AirControl paused.")

    elif action in ("resume", "unpause"):
        ok, msg = controller.resume()
        if not ok:
            return outcome.failed("aircontrol", msg, state=controller.current_state)
        return outcome.done("aircontrol", state="active", detail="AirControl resumed.")

    elif action in ("toggle_pause", "toggle"):
        if not controller.is_running:
            ok, msg = controller.start()
            return outcome.done("aircontrol", state="active", detail="AirControl started.") if ok else outcome.failed("aircontrol", msg)
        ok, msg = controller.toggle_pause()
        state_str = "paused" if controller.is_paused else "active"
        return outcome.done("aircontrol", state=state_str, detail=f"AirControl {state_str}.")

    elif action in ("set_sensitivity", "sensitivity"):
        if value is not None:
            try:
                new_sens = controller.set_sensitivity(float(value))
                return outcome.done("aircontrol", sensitivity=new_sens, detail=f"Sensitivity set to {new_sens:.1f}.")
            except Exception as e:
                return outcome.failed("aircontrol", f"Invalid sensitivity value: {e}")
        return outcome.done("aircontrol", sensitivity=controller.config.cursor_sensitivity)

    elif action in ("increase_sensitivity", "faster"):
        cur = controller.config.cursor_sensitivity
        new_sens = controller.set_sensitivity(cur + 0.3)
        return outcome.done("aircontrol", sensitivity=new_sens, detail=f"Sensitivity increased to {new_sens:.1f}.")

    elif action in ("decrease_sensitivity", "reduce_sensitivity", "slower"):
        cur = controller.config.cursor_sensitivity
        new_sens = controller.set_sensitivity(cur - 0.3)
        return outcome.done("aircontrol", sensitivity=new_sens, detail=f"Sensitivity decreased to {new_sens:.1f}.")

    elif action in ("toggle_preview", "preview", "show_preview", "hide_preview"):
        if action == "show_preview":
            controller.config.show_preview = True
        elif action == "hide_preview":
            controller.config.show_preview = False
        else:
            controller.config.show_preview = not controller.config.show_preview
        status = "shown" if controller.config.show_preview else "hidden"
        return outcome.done("aircontrol", preview=controller.config.show_preview, detail=f"Camera tracking preview {status}.")

    elif action in ("set_preset", "preset"):
        preset_name = str(value or "balanced").strip().lower()
        if preset_name not in ("precise", "balanced", "fast"):
            preset_name = "balanced"
        applied = controller.set_preset(preset_name)
        return outcome.done("aircontrol", preset=applied, detail=f"AirControl preset set to '{applied}'.")

    elif action in ("diagnostics", "telemetry"):
        diag = controller.get_diagnostics()
        return outcome.done("aircontrol", **diag, detail=f"AirControl status: {diag['state']}, {diag['fps']} FPS, {diag['inference_ms']}ms inference.")

    elif action in ("status", "check"):
        state = controller.current_state
        return outcome.done(
            "aircontrol",
            state=state,
            running=controller.is_running,
            paused=controller.is_paused,
            detail=f"AirControl is currently {state.lower()}."
        )

    else:
        return outcome.failed("aircontrol", f"Unknown AirControl action '{action}'. Use enable, disable, pause, resume, status, or sensitivity.")


TOOL = {
    "name": "gesture_control",
    "description": (
        "Controls JARVIS AirControl — the touchless hand-gesture desktop control system. "
        "Use when the user asks to enable, start, activate, disable, stop, pause, resume, "
        "adjust sensitivity, or toggle the hand-tracking camera preview. "
        "Actions: 'enable' (start hand control), 'disable' (stop hand control), "
        "'pause' (temporarily freeze cursor), 'resume' (continue tracking), "
        "'increase_sensitivity', 'decrease_sensitivity', 'toggle_preview', or 'status'."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "description": (
                    "The AirControl operation to execute: 'enable', 'disable', 'pause', "
                    "'resume', 'increase_sensitivity', 'decrease_sensitivity', "
                    "'set_sensitivity', 'toggle_preview', 'status'."
                ),
            },
            "value": {
                "type": "NUMBER",
                "description": "Optional numeric value, e.g. for set_sensitivity (0.5 to 3.0).",
            },
        },
        "required": ["action"],
    },
    "handler": gesture_control,
}
