#!/usr/bin/env python

# Copyright 2026 HyeTech

"""Collapsing of repeated read_channel debug messages."""

from __future__ import annotations

import logging
from threading import Lock

import pytest

from htmiko.base_connection import BaseConnection
from htmiko.base_connection import SecretsFilter
from htmiko.exceptions import ReadException
from htmiko.exceptions import ReadTimeout

LOGGER = "htmiko.base_connection"
PREFIX = "[dev1:22] "


class FakeChannel:
    """Returns queued reads, then empty strings forever."""

    def __init__(self, reads=None, error=None):
        self.reads = list(reads or [])
        self.error = error
        self.writes = []

    def read_channel(self):
        if self.reads:
            return self.reads.pop(0)
        if self.error is not None:
            raise self.error
        return ""

    def write_channel(self, out_data):
        self.writes.append(out_data)


class FakeConnection(BaseConnection):
    """Skips BaseConnection.__init__, like the other unit-test fakes."""

    def __init__(self, channel, **kwargs):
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
        for key, value in kwargs.items():
            setattr(self, key, value)


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock(monkeypatch):
    fake = FakeClock()
    monkeypatch.setattr("htmiko.base_connection.time.monotonic", fake)
    return fake


@pytest.fixture
def messages(caplog):
    caplog.set_level(logging.DEBUG, logger=LOGGER)

    def get(prefix=PREFIX):
        """Messages from htmiko.base_connection, after checking the connection prefix."""
        msgs = [r.getMessage() for r in caplog.records if r.name == LOGGER]
        for msg in msgs:
            assert msg.startswith(prefix), msg
        return [msg[len(prefix) :] for msg in msgs]

    return get


def test_repeats_collapsed_and_summarized_on_new_data(clock, messages):
    conn = FakeConnection(FakeChannel(["", "", "", "", "data"]))
    for _ in range(5):
        conn.read_channel()
    assert messages() == [
        "read_channel: ",
        "read_channel: read '' 3 times",
        "read_channel: data",
    ]


def test_summary_emitted_every_interval(clock, messages):
    conn = FakeConnection(FakeChannel())
    conn.read_channel()  # first, logged in full
    for _ in range(3):  # repeats start the window at t=1000
        conn.read_channel()
    clock.now += 5.0
    conn.read_channel()  # interval reached
    for _ in range(2):  # new window
        conn.read_channel()
    assert messages() == [
        "read_channel: ",
        "read_channel: read '' 4 times",
    ]
    assert conn._read_repeat_count == 2


def test_interval_not_reached_logs_nothing(clock, messages):
    conn = FakeConnection(FakeChannel())
    conn.read_channel()
    clock.now += 4.9
    conn.read_channel()
    clock.now += 0.09
    conn.read_channel()
    assert messages() == ["read_channel: "]


def test_write_channel_flushes_and_resets(clock, messages):
    conn = FakeConnection(FakeChannel())
    conn.read_channel()
    conn.read_channel()
    conn.read_channel()
    conn.write_channel("show ver\n")
    conn.read_channel()
    msgs = messages()
    assert msgs[0] == "read_channel: "
    assert msgs[1] == "read_channel: read '' 2 times"
    assert msgs[2].startswith("write_channel:")
    # reset: first empty read after a write is logged again in full
    assert msgs[3] == "read_channel: "


def test_long_repeated_data_truncated(clock, messages):
    chunk = "x" * 200
    conn = FakeConnection(FakeChannel([chunk, chunk]), read_log_max_len=10)
    conn.read_channel()
    conn.read_channel()
    conn._flush_read_repeats()
    msgs = messages()
    assert msgs[0] == f"read_channel: {chunk}"  # first occurrence in full
    assert msgs[1] == "read_channel: read 'xxxxxxxxxx...(truncated)' 1 times"


def test_secret_scrubbed_before_truncation(clock, messages):
    secret = "hunter2secret"
    chunk = "Password: " + secret + " more text"
    conn = FakeConnection(FakeChannel([chunk, chunk]), read_log_max_len=14)
    conn._secrets_filter = SecretsFilter(no_log={"password": secret})
    conn.read_channel()
    conn.read_channel()
    conn._flush_read_repeats()
    summary = messages()[-1]
    # a partial secret ("hunt") would have survived if truncated first
    assert "hunt" not in summary
    assert summary == "read_channel: read 'Password: ****...(truncated)' 1 times"


def test_secret_scrubbed_before_repr_escaping(clock, messages):
    secret = "pa'ss\\word"
    conn = FakeConnection(FakeChannel([secret, secret]))
    conn._secrets_filter = SecretsFilter(no_log={"password": secret})
    conn.read_channel()
    conn.read_channel()
    conn._flush_read_repeats()
    assert messages()[-1] == "read_channel: read '********' 1 times"


def test_read_until_pattern_timeout_flushes(clock, messages):
    conn = FakeConnection(FakeChannel())
    with pytest.raises(ReadTimeout):
        conn.read_until_pattern(pattern="never", read_timeout=0.05)
    msgs = messages()
    assert msgs[0] == "read_channel: "
    assert msgs[-1].startswith("read_channel: read '' ")
    assert conn._read_repeat_count == 0


def test_read_until_pattern_found_flushes_first(clock, messages):
    conn = FakeConnection(FakeChannel(["", "", "", "prompt#"]))
    conn.read_until_pattern(pattern="#", read_timeout=5)
    assert messages() == [
        "read_channel: ",
        "read_channel: read '' 2 times",
        "read_channel: prompt#",
        "Pattern found: (#) prompt#",
    ]


def test_read_channel_timing_flushes_on_return(clock, messages, monkeypatch):
    monkeypatch.setattr("htmiko.base_connection.time.sleep", lambda s: None)
    conn = FakeConnection(FakeChannel(["", "", "output"]))
    result = conn.read_channel_timing(last_read=0, read_timeout=5)
    assert result == "output"
    # after "output" it reads until two empty reads, then flushes on return
    assert messages() == [
        "read_channel: ",
        "read_channel: read '' 1 times",
        "read_channel: output",
        "read_channel: ",
        "read_channel: read '' 1 times",
    ]
    assert conn._read_repeat_count == 0


def test_read_exception_flushes(clock, messages):
    conn = FakeConnection(FakeChannel(["", "", ""], error=ReadException("closed")))
    for _ in range(3):
        conn.read_channel()
    with pytest.raises(ReadException):
        conn.read_channel()
    assert messages()[-1] == "read_channel: read '' 2 times"


def test_defaults_work_without_init(clock, messages):
    """Class-level defaults cover subclasses/fakes that skip __init__."""

    class Bare(BaseConnection):
        def __init__(self):
            pass

    conn = Bare()
    conn._log_read("")
    conn._log_read("")
    conn._flush_read_repeats(reset=True)
    # no host/port set: prefix falls back to "[:]"
    assert messages(prefix="[:] ") == [
        "read_channel: ",
        "read_channel: read '' 1 times",
    ]
