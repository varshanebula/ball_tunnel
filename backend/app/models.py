"""Robot states, operating modes and the allowed transitions between states.

Every state change goes through RobotStateManager._transition(), which rejects anything not
listed in ALLOWED and records old/new state, reason, actor and timestamp in state_history.
"""
from __future__ import annotations

from enum import Enum


class RobotState(str, Enum):
    OFFLINE = "OFFLINE"                          # no verified link since start-up (initial state)
    COMMUNICATION_LOST = "COMMUNICATION_LOST"    # link was up and dropped / heartbeat lost
    HOME = "HOME"                                # verified at home, idle, not in the relay
    RELAY = "RELAY"                              # verified at home, taking part in the ball relay
    PREPARING = "PREPARING"                      # PRESENT acknowledged, lowering the screen
    PRESENTING = "PRESENTING"                    # screen down (confirmed by DONE or controller status)
    RETURNING = "RETURNING"                      # RAISE / HOME acknowledged, moving up
    FAULT = "FAULT"                              # controller error, timeout or unverified pose
    MAINTENANCE = "MAINTENANCE"                  # taken out of service by an operator


class OperatingMode(str, Enum):
    PRODUCTION = "PRODUCTION"        # visitor-driven: needs real ECI + verified controllers
    COMMISSIONING = "COMMISSIONING"  # technician-approved robot tests, no visitor events
    MAINTENANCE = "MAINTENANCE"      # approved maintenance on robots in MAINTENANCE state


S = RobotState
UNAVAILABLE = {S.OFFLINE, S.COMMUNICATION_LOST, S.FAULT, S.MAINTENANCE}
STABLE_UP = {S.HOME, S.RELAY}

ALLOWED: dict[RobotState, set[RobotState]] = {
    # recovery targets (HOME / PRESENTING / FAULT) are reached only after a controller status check
    S.OFFLINE: {S.HOME, S.PRESENTING, S.FAULT, S.MAINTENANCE},
    S.COMMUNICATION_LOST: {S.HOME, S.PRESENTING, S.FAULT, S.MAINTENANCE},
    S.HOME: {S.RELAY, S.PREPARING, S.RETURNING, S.FAULT, S.COMMUNICATION_LOST, S.MAINTENANCE},
    S.RELAY: {S.HOME, S.PREPARING, S.FAULT, S.COMMUNICATION_LOST},
    S.PREPARING: {S.PRESENTING, S.FAULT, S.COMMUNICATION_LOST},
    S.PRESENTING: {S.RETURNING, S.FAULT, S.COMMUNICATION_LOST, S.MAINTENANCE},
    S.RETURNING: {S.HOME, S.FAULT, S.COMMUNICATION_LOST},
    S.FAULT: {S.HOME, S.PRESENTING, S.RETURNING, S.COMMUNICATION_LOST, S.MAINTENANCE},
    S.MAINTENANCE: {S.HOME, S.PRESENTING, S.FAULT, S.COMMUNICATION_LOST},
}


def can_transition(src: RobotState, dst: RobotState) -> bool:
    return dst in ALLOWED[src]


ACTIVITY = {
    S.OFFLINE: "No controller link",
    S.COMMUNICATION_LOST: "Controller link lost",
    S.HOME: "Home, idle",
    S.RELAY: "In the ball relay",
    S.PREPARING: "Lowering screen",
    S.PRESENTING: "Screen down",
    S.RETURNING: "Raising to home",
    S.FAULT: "Fault",
    S.MAINTENANCE: "Maintenance",
}
