#!/usr/bin/env python

# Copyright 2026 HyeTech

"""send_command's two timers: read_timeout (no new output for that long)
and abs_timeout (the whole command), and finding the prompt in output that
arrives in pieces."""

from __future__ import annotations

from threading import Lock

import pytest

from htmiko.base_connection import SEARCH_OVERLAP
from htmiko.base_connection import BaseConnection
from htmiko.exceptions import ReadTimeout


class TimedChannel:
    """Each read gives the next (seconds to wait first, data) once the
    clock reaches it; "" until then and after the last."""

    def __init__(self, clock, reads):
        self.clock = clock
        self.reads = list(reads)
        self.due = clock.now + (self.reads[0][0] if self.reads else 0)

    def read_channel(self):
        if self.reads and self.clock.now >= self.due:
            _, data = self.reads.pop(0)
            if self.reads:
                self.due = self.clock.now + self.reads[0][0]
            return data
        return ""

    def write_channel(self, out_data):
        pass


class FakeConnection(BaseConnection):
    """Skips BaseConnection.__init__, like the other unit-test fakes."""

    def __init__(self, channel):
        self.channel = channel
        self.host = "dev1"
        self.port = 22
        self.session_timeout = 10
        self._session_locker = Lock()
        self.disable_lf_normalization = True
        self.ansi_escape_codes = False
        self.session_log = None
        self._read_buffer = ""
        self.read_timeout_override = None
        self.encoding = "utf-8"
        self.base_prompt = "r1"
        self.RETURN = "\n"
        self.RESPONSE_RETURN = "\n"
        self.global_cmd_verify = None


class Clock:
    """time.time that moves only when send_command sleeps."""

    def __init__(self):
        self.now = 1000.0

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


@pytest.fixture
def clock(monkeypatch):
    fake = Clock()
    monkeypatch.setattr("htmiko.base_connection.time.time", fake.time)
    monkeypatch.setattr("htmiko.base_connection.time.sleep", fake.sleep)
    return fake


def send(clock, reads, **kwargs):
    connection = FakeConnection(TimedChannel(clock, reads))
    return connection.send_command(
        "show run",
        expect_string=r"(?m)^r1#",
        cmd_verify=False,
        strip_prompt=False,
        strip_command=False,
        **kwargs,
    )


@pytest.mark.parametrize(
    ("reads", "kwargs"),
    [
        pytest.param(
            [(0, "a\n"), (8, "b\n"), (8, "r1#")],
            {"read_timeout": 10},
            id="pauses shorter than read_timeout",
        ),
        pytest.param(
            [(0, "a\n"), *[(5, "line\n")] * 30, (5, "r1#")],
            {"read_timeout": 10, "abs_timeout": 200},
            id="a slow command within abs_timeout",
        ),
    ],
)
def test_found(clock, reads, kwargs):
    assert send(clock, reads, **kwargs).endswith("r1#")


@pytest.mark.parametrize(
    ("reads", "kwargs", "message"),
    [
        pytest.param(
            [(0, "a\n"), (12, "r1#")],
            {"read_timeout": 10},
            "Relative read timer value of 10",
            id="silence longer than read_timeout",
        ),
        pytest.param(
            [(0, "a\n"), *[(5, "line\n")] * 30, (5, "r1#")],
            {"read_timeout": 10, "abs_timeout": 60},
            "Absolute timer value of 60",
            id="output that keeps coming past abs_timeout",
        ),
    ],
)
def test_timed_out(clock, reads, kwargs, message):
    with pytest.raises(ReadTimeout, match=message) as raised:
        send(clock, reads, **kwargs)
    assert raised.value.output.startswith("a\n")


def test_the_prompt_arriving_as_a_timer_runs_out_still_counts(clock):
    # the device was silent exactly as long as read_timeout allows, then the
    # prompt came; the old loop looked at the timers before the new output
    reads = [(0, "a\n"), (10.0, "r1#")]

    assert send(clock, reads, read_timeout=10.0).endswith("r1#")


def test_a_prompt_split_across_reads_is_found(clock):
    big = "x" * (SEARCH_OVERLAP * 3) + "\n"
    reads = [(0, "a\n"), (0.1, big), (0.1, "r"), (0.1, "1#")]

    assert send(clock, reads).endswith("r1#")


def test_a_prompt_in_the_middle_of_a_line_isnt_the_end(clock):
    reads = [(0, "description r1#\n"), (0.1, "r1#")]

    output = send(clock, reads)

    assert output == "description r1#\nr1#"
