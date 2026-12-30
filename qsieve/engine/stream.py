# Copyright (C) 2026 Krzysztof Suchcicki
# SPDX-License-Identifier: AGPL-3.0-or-later
"""One streamed answer, whichever engine gives it.

Every engine client posts a request, reads lines and fills a ChatResult. What
they share lives here: the time limit covers the whole answer, an abort works
at any moment, and hanging up makes the engine stop generating.
"""

from __future__ import annotations

import queue
import socket
import threading
import time
import zlib
from dataclasses import dataclass
from typing import Any, Callable

import httpx


@dataclass
class ChatResult:
    text: str = ""
    error: str | None = None
    ttft_ms: int | None = None         # without load_ms
    duration_ms: int | None = None     # without load_ms
    load_ms: int | None = None         # time the engine spent loading the model
    tps: float | None = None
    prompt_tps: float | None = None    # reading speed, cached tokens not counted
    prompt_tokens: int | None = None
    eval_tokens: int | None = None
    done_reason: str | None = None
    thinking: str = ""
    timed_out: bool = False


class EngineError(Exception):
    """An engine answered, but not with what we asked for."""


class _Cancel:
    """Hangs up a request from another thread. httpx has no call for that, so
    catch the socket as the connection opens and shut it down."""

    def __init__(self) -> None:
        self._sock: socket.socket | None = None
        self._cancelled = False
        self._lock = threading.Lock()

    def trace(self, event: str, info: dict[str, Any]) -> None:
        if event == "connection.connect_tcp.complete":
            with self._lock:
                self._sock = info["return_value"].get_extra_info("socket")
                if self._cancelled:
                    self._hang_up()

    def cancel(self) -> None:
        with self._lock:
            self._cancelled = True
            self._hang_up()

    def _hang_up(self) -> None:
        if self._sock is not None:
            try:
                self._sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


# A model caught in a loop writes the same lines until its token or time limit,
# which can take a quarter of an hour and never ends in an answer. Text that
# repeats compresses to almost nothing. The limits are strict on purpose: a
# correct step-by-step simulation also repeats itself, down to a ratio of about
# 0.1. Checked on 1349 stored answers: no solved case would have been cut.
# The long view is for loops with a long round: one model went through the same
# list of 800 words 75 times, and 12,000 characters hold only three rounds.
LOOP_VIEWS = (12_000, 48_000)     # characters looked at
LOOP_RATIO = 0.06         # compressed size / size
LOOP_EVERY = 2_000        # new characters between two looks


class Answer:
    """What a client's line parser writes into."""

    def __init__(self, on_delta: Callable[[str], None] | None = None) -> None:
        self.result = ChatResult()
        self.t0 = time.monotonic()
        self.first_at: float | None = None
        self.last_at: float | None = None
        self._text: list[str] = []
        self._thinking: list[str] = []
        self._on_delta = on_delta
        self.looping = False
        self._recent = ""         # the end of thinking and text together
        self._unchecked = 0

    def _watch(self, delta: str) -> None:
        self._recent += delta
        self._unchecked += len(delta)
        if self._unchecked >= LOOP_EVERY:
            self._unchecked = 0
            self._recent = self._recent[-LOOP_VIEWS[-1]:]
            views = [self._recent[-n:].encode() for n in LOOP_VIEWS if len(self._recent) >= n]
            self.looping = any(len(zlib.compress(raw)) < LOOP_RATIO * len(raw) for raw in views)

    def _mark(self) -> None:
        self.last_at = time.monotonic()
        if self.first_at is None:
            self.first_at = self.last_at

    def think(self, delta: str | None) -> None:
        if delta:
            self._mark()
            self._thinking.append(delta)
            self._watch(delta)

    def say(self, delta: str | None) -> None:
        if delta:
            self._mark()
            self._text.append(delta)
            self._watch(delta)
            if self._on_delta:
                self._on_delta(delta)

    def finish(self) -> ChatResult:
        r = self.result
        r.text = "".join(self._text)
        r.thinking = "".join(self._thinking)
        # Loading a model is not part of answering. Kept apart, so that the
        # first case of a run compares with the others, and engines that load
        # at start compare with those that load on the first request.
        load = (r.load_ms or 0) / 1000
        r.duration_ms = int(max(0.0, time.monotonic() - self.t0 - load) * 1000)
        if self.first_at is not None:
            r.ttft_ms = int(max(0.0, self.first_at - self.t0 - load) * 1000)
        return r


def stream(
    base_url: str,
    path: str,
    body: dict[str, Any],
    answer: Answer,
    on_line: Callable[[str], bool],
    *,
    engine: str,
    timeout_s: float,
    headers: dict[str, str] | None = None,
    abort: Callable[[], bool] | None = None,
) -> ChatResult:
    """POST `body` and pass each line to `on_line` until it returns True (the
    answer is complete). It may raise EngineError for errors sent in-band."""
    result = answer.result
    deadline = answer.t0 + timeout_s

    # A reader thread feeds the queue so that the time limit and an abort
    # apply at any moment: while the model loads, in the middle of a silent
    # prefill, and against a model that never stops talking.
    lines: queue.Queue[str | Exception | None] = queue.Queue()
    conn = _Cancel()

    def read() -> None:
        try:
            with httpx.Client(base_url=base_url, headers=headers) as cli, cli.stream(
                "POST", path, json=body,
                timeout=httpx.Timeout(None, connect=30.0),
                extensions={"trace": conn.trace},
            ) as resp:
                if resp.status_code != 200:
                    text = resp.read().decode(errors="replace")[:500]
                    lines.put(EngineError(f"{engine} HTTP {resp.status_code}: {text}"))
                    return
                for line in resp.iter_lines():
                    lines.put(line)
            lines.put(None)
        except Exception as e:
            lines.put(e)

    threading.Thread(target=read, daemon=True, name=f"{engine}-chat").start()

    done = False
    try:
        while not done:
            if abort and abort():
                result.error = "aborted"
                break
            left = deadline - time.monotonic()
            if left <= 0:
                result.timed_out = True
                result.error = f"timeout after {timeout_s:g}s"
                break
            try:
                item = lines.get(timeout=min(left, 0.25))
            except queue.Empty:
                continue
            if item is None:
                result.error = f"{engine} closed the stream before the answer was complete"
                break
            if isinstance(item, Exception):
                result.error = (str(item) if isinstance(item, EngineError)
                                else f"{engine} error: {item or type(item).__name__}")
                break
            if not item:
                continue
            try:
                done = on_line(item)
            except EngineError as e:
                result.error = str(e)
                break
            if answer.looping and not done:
                result.done_reason = "loop"     # what it wrote is graded as usual
                break
    finally:
        if not done:
            conn.cancel()     # the engine stops generating when we hang up
    return answer.finish()
