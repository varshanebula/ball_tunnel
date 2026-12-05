import pytest

from app.controllers import Command, Pose
from app.controllers.protocol import (ProtocolError, encode_command, encode_ping, encode_status, parse_line,
                                      status_from_fields)
from app.models import ALLOWED, RobotState, can_transition

S = RobotState


def test_all_nine_states_have_rules():
    assert set(ALLOWED) == set(RobotState)
    assert {s.value for s in RobotState} == {"HOME", "PREPARING", "PRESENTING", "RETURNING", "RELAY", "OFFLINE",
                                             "FAULT", "MAINTENANCE", "COMMUNICATION_LOST"}


@pytest.mark.parametrize("src,dst", [
    (S.HOME, S.PREPARING), (S.PREPARING, S.PRESENTING), (S.PRESENTING, S.RETURNING), (S.RETURNING, S.HOME),
    (S.HOME, S.RELAY), (S.RELAY, S.PREPARING), (S.OFFLINE, S.HOME), (S.COMMUNICATION_LOST, S.PRESENTING),
    (S.FAULT, S.RETURNING), (S.HOME, S.MAINTENANCE), (S.MAINTENANCE, S.HOME), (S.RELAY, S.COMMUNICATION_LOST),
])
def test_valid_transitions(src, dst):
    assert can_transition(src, dst)


@pytest.mark.parametrize("src,dst", [
    (S.OFFLINE, S.RELAY), (S.OFFLINE, S.PREPARING), (S.COMMUNICATION_LOST, S.RELAY), (S.PRESENTING, S.HOME),
    (S.PRESENTING, S.RELAY), (S.PREPARING, S.RETURNING), (S.FAULT, S.RELAY), (S.RETURNING, S.RELAY),
    (S.MAINTENANCE, S.RELAY), (S.RELAY, S.MAINTENANCE), (S.PREPARING, S.MAINTENANCE), (S.RETURNING, S.PREPARING),
])
def test_invalid_transitions(src, dst):
    assert not can_transition(src, dst)


def test_no_state_skips_status_verification_after_link_loss():
    # leaving OFFLINE / COMMUNICATION_LOST only leads to states that require a status read
    for src in (S.OFFLINE, S.COMMUNICATION_LOST):
        assert ALLOWED[src] <= {S.HOME, S.PRESENTING, S.FAULT, S.MAINTENANCE}


def test_encode():
    assert encode_command("abc123", Command.THROW) == b"CMD abc123 THROW\n"
    assert encode_status("r1") == b"STATUS r1\n"
    assert encode_ping(7) == b"PING 7\n"
    with pytest.raises(ProtocolError):
        encode_command("bad id", Command.HOME)


def test_parse_messages():
    m = parse_line(b"HELLO R1 boot42 ver=1.0\r\n")
    assert (m.kind, m.ident, m.session, m.fields) == ("HELLO", "R1", "boot42", {"ver": "1.0"})
    assert parse_line("ACK c1").ident == "c1"
    nak = parse_line("NAK c1 arm not at home")
    assert nak.reason == "arm not at home"
    e = parse_line("EVT 5 c1 RELEASE t=12")
    assert (e.seq, e.ident, e.event, e.fields) == (5, "c1", "RELEASE", {"t": "12"})
    assert parse_line("EVT 6 - ERROR code=E1234").ident is None
    st = status_from_fields(parse_line("STATUS q1 pose=PRESENT busy=- error=- mode=REPEAT estop=0").fields)
    assert st.pose is Pose.PRESENT and st.busy_command_id is None and st.error is None and st.estop is False
    st2 = status_from_fields({"pose": "weird", "busy": "c9", "error": "E5", "estop": "1"})
    assert st2.pose is Pose.UNKNOWN and st2.busy_command_id == "c9" and st2.error == "E5" and st2.estop


@pytest.mark.parametrize("line", [
    "", "FOO 1", "ACK", "ACK a b", "EVT x c1 DONE", "EVT -1 c1 DONE", "EVT 1 c1 JUMP", "STATUS q1 busy=-",
    "HELLO R1", "PONG x", "EVT 1 c1 DONE novalue", "ACK cé1", "A" * 2000,
])
def test_malformed_lines_rejected(line):
    with pytest.raises(ProtocolError):
        parse_line(line)
