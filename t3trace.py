"""Retain correlation metadata before T3 rotates away its native RPC traces."""

import json
import os
import re
from pathlib import Path

TRACE_NAME = "server.trace.ndjson"
TRACE_ROTATIONS = 10
SCAN_LIMIT = 20 * 1024 * 1024
COMMAND_ID = re.compile(r"t3-usage-failover:[0-9a-f-]{36}(?::[a-z0-9-]{1,32}){0,3}")
DISPATCH_SPANS = {"ws.rpc.orchestration.dispatchCommand", "orchestrationV2.dispatch.withReceipt"}


def dispatch_span(line, recovery_threads=()):
    if b"t3-usage-failover:" not in line and (not recovery_threads or b"thread.stop" not in line):
        return None
    try:
        span = json.loads(line)
    except (ValueError, UnicodeError):
        return None
    if not isinstance(span, dict):
        return None
    name = span.get("name")
    if not isinstance(name, str) or name not in DISPATCH_SPANS:
        return None
    attributes = span.get("attributes") or {}
    if not isinstance(attributes, dict):
        return None
    command_type = attributes.get("orchestration_v2.command_type")
    thread = attributes.get("orchestration_v2.thread_id")
    trace = span.get("traceId")
    if (not isinstance(thread, str) or len(thread) > 1024 or not isinstance(trace, str)
            or not re.fullmatch(r"[a-f0-9]{32}", trace)):
        return None
    command = attributes.get("orchestration_v2.command_id")
    if command_type == "thread.stop":
        if thread not in recovery_threads:
            return None
        # Stop commands can come from outside the watchdog. Their IDs are unnecessary.
        command = None
    elif (command_type not in ("provider.switch", "provider-session.detach", "message.dispatch")
          or not isinstance(command, str) or not COMMAND_ID.fullmatch(command)):
        return None
    result = span.get("exit")
    exit_tag = result.get("_tag") if isinstance(result, dict) else None
    duration = span.get("durationMs")
    started = span.get("startTimeUnixNano")
    if isinstance(started, str) and started.isascii() and started.isdecimal() and len(started) <= 20:
        started = int(started)
    return {
        "command": command, "command_type": command_type, "thread": thread, "trace_id": trace, "span_name": name,
        "span_exit": exit_tag if exit_tag in ("Success", "Failure", "Defect", "Interrupted") else None,
        "duration_ms": duration if isinstance(duration, (int, float)) else None,
        "span_started_ns": started if isinstance(started, int) else None,
    }


def capture_dispatch_traces(log_dir, state, audit):
    """Scan only new trace bytes, following the cursor across numbered rotations."""
    recovery_threads = {item["thread"] for item in (state.get("pending_wakeups") or {}).values()}
    # A bounded scan may reach a stop command after the wake has already finished.
    for thread, info in (state.get("threads") or {}).items():
        if info.get("attempts"):
            recovery_threads.add(thread)
            recovery_threads.update(a["parent"] for a in info["attempts"] if a.get("parent"))
    root = Path(log_dir)
    segments = []
    for rotation in range(TRACE_ROTATIONS, -1, -1):
        path = root / (f"{TRACE_NAME}.{rotation}" if rotation else TRACE_NAME)
        try:
            stat = path.stat()
        except FileNotFoundError:
            continue
        segments.append((path, stat.st_dev, stat.st_ino, stat.st_size))
    if not segments:
        if not state.get("t3_trace_unavailable"):
            audit("t3_trace_unavailable")
            state["t3_trace_unavailable"] = True
        return
    if state.pop("t3_trace_unavailable", None):
        audit("t3_trace_available")

    cursor = state.get("t3_trace_cursor")
    offset = 0
    if cursor:
        index = next((i for i, (_, device, inode, size) in enumerate(segments)
                      if (device, inode) == (cursor["device"], cursor["inode"]) and size >= cursor["offset"]), None)
        if index is None:
            # Scan all surviving files. A lost cursor says nothing about which
            # retained rotation contains the next watchdog dispatch.
            audit("t3_trace_gap", reason="cursor_rotated_or_truncated", retained_segments=len(segments))
        else:
            offset = cursor["offset"]
            segments = segments[index:]
    else:
        segments = segments[-1:]

    scanned = 0
    for path, device, inode, _ in segments:
        try:
            stream = path.open("rb")
        except FileNotFoundError:
            return  # try again with the new names after rotation
        with stream:
            # A path can rotate between the stat and open. Resume by inode on the next pass.
            actual = os.fstat(stream.fileno())
            if (actual.st_dev, actual.st_ino) != (device, inode):
                return
            stream.seek(offset)
            while scanned < SCAN_LIMIT:
                line = stream.readline()
                if not line or not line.endswith(b"\n"):
                    break
                scanned += len(line)
                span = dispatch_span(line, recovery_threads)
                if span:
                    event = "t3_recovery_stop_span" if span["command_type"] == "thread.stop" else "t3_rpc_span"
                    audit(event, **span)
                offset = stream.tell()
            state["t3_trace_cursor"] = {"device": device, "inode": inode, "offset": offset}
            if scanned >= SCAN_LIMIT:
                return
        offset = 0
