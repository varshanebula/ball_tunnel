"""Kiosk screen management: decides what each robot screen shows. No robot control here.

Views
  ball         relay running and this robot takes part: 3D ball animation
  eci_video    screen lowering / lowered and ECI's display page is hosted: ECI's own page is shown
  presenting   screen lowered but ECI's page is not hosted: neutral "Phase k" card (no visitor data)
  standby      robot up and idle, relay not running
  unavailable  robot OFFLINE / COMMUNICATION_LOST / FAULT
  maintenance  robot in maintenance
  (IO trial)   ball while a trigger show runs on this robot; standby between shows

`eci_display_url` is ECI's own display page for this phase (/display/phase-k). The kiosk keeps it
loaded (hidden unless the view is eci_video) whenever it is set. While it is loaded ECI counts that
display station as online and gives it visitors, so it is set only when this robot can present:
  * eci.display_url is configured, the robot is not unavailable / in maintenance, and
  * visitor-driven coordination is active (PRODUCTION, armed, ECI ready), or the screen is already
    lowering / lowered (a visitor already on it keeps its display if the ECI link drops).
Otherwise ECI sees the station offline and, by its own rules, holds visitors until it is back.

`eci` tells the kiosk whether to show the "NEBULA ECI not connected" banner. Visitor content is
only ever shown when it comes from a READY ECI link.
"""
from __future__ import annotations

from .eci import EciAdapter
from .manager import Robot
from .models import OperatingMode, RobotState

S = RobotState


LOWERED = (S.PREPARING, S.PRESENTING, S.RETURNING)


def eci_display_url(robot: Robot, eci: EciAdapter, automation_active: bool) -> str | None:
    base = eci.settings.display_url
    if not base or robot.state in (S.MAINTENANCE, S.OFFLINE, S.COMMUNICATION_LOST, S.FAULT):
        return None
    if not (automation_active or robot.state in (S.PREPARING, S.PRESENTING)):
        return None
    return base.replace("{phase}", str(robot.cfg.phase))


def kiosk_view(robot: Robot, eci: EciAdapter, relay_enabled: bool, mode: OperatingMode,
               automation_active: bool = False, trigger_robot: bool = False, trigger_show: bool = False,
               trigger_video_url: str | None = None) -> dict:
    """trigger_robot / trigger_show: single-robot trial ([io_trigger]). While a trigger show runs the screen
    plays the trigger video (view "trigger_video") or else the ball; between shows a robot with no motion link
    shows standby instead of "not available". trigger_video_url is sent all the time so the screen keeps the
    video loaded and can start it on the exact frame."""
    info = eci.phase(robot.cfg.phase)
    display = eci_display_url(robot, eci, automation_active)
    view, message, video = "standby", "", None
    if trigger_show:
        view = "trigger_video" if trigger_video_url else "ball"
    elif trigger_robot and robot.state == S.OFFLINE:
        view = "standby"
    elif robot.state == S.MAINTENANCE:
        view, message = "maintenance", "Maintenance"
    elif robot.state in (S.OFFLINE, S.COMMUNICATION_LOST, S.FAULT):
        view, message = "unavailable", "Robot not available"
    elif display and robot.state in LOWERED:
        view, video = "eci_video", display
    elif robot.state in LOWERED:
        view = "presenting"
        message = {S.PREPARING: "Screen lowering", S.RETURNING: "Returning to the roof"}.get(robot.state, "")
    elif robot.state == S.RELAY and relay_enabled:
        view = "ball"
    return {
        "robot": robot.id, "phase": robot.cfg.phase, "cpu": robot.cfg.cpu, "view": view, "message": message,
        "video_url": video, "eci_display_url": display,
        "trigger_video_url": trigger_video_url if trigger_robot else None,
        "eci_station": info.station_state if info else None, "robot_state": robot.state.value, "mode": mode.value,
        "eci": {"state": eci.status.state, "ready": eci.ready,
                "message": "" if eci.ready else "NEBULA ECI connection unavailable"},
    }


def unassigned_view(name: str, mode: OperatingMode, eci: EciAdapter) -> dict:
    """A kiosk screen that is not assigned to any robot yet: it shows its own name until the dashboard assigns it."""
    return {
        "robot": None, "screen": name, "phase": None, "cpu": None, "view": "unassigned",
        "message": "Not assigned to a robot: choose one on the dashboard (Screens)",
        "video_url": None, "eci_display_url": None, "trigger_video_url": None, "eci_station": None,
        "robot_state": None, "mode": mode.value,
        "eci": {"state": eci.status.state, "ready": eci.ready,
                "message": "" if eci.ready else "NEBULA ECI connection unavailable"},
    }
