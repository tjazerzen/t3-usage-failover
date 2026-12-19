import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from t3trace import TRACE_NAME, capture_dispatch_traces, dispatch_span


def trace_row(trace_id="a" * 32, command="t3-usage-failover:12345678-1234-1234-1234-123456789abc:switch",
              name="ws.rpc.orchestration.dispatchCommand"):
    return (json.dumps({
        "name": name, "traceId": trace_id,
        "startTimeUnixNano": "1797441979123456789", "durationMs": 42.5,
        "attributes": {"orchestration_v2.command_id": command, "orchestration_v2.thread_id": "child",
                       "orchestration_v2.command_type": "provider.switch", "rpc.payload": "private text"},
        "exit": {"_tag": "Failure", "cause": "private error"},
    }) + "\n").encode()


class NativeTraceTest(unittest.TestCase):
    def test_stop_spans_only_record_redacted_metadata_for_recovery_threads(self):
        with tempfile.TemporaryDirectory() as tmp:
            stop = json.loads(trace_row(command="private external id", name="orchestrationV2.dispatch.withReceipt"))
            attributes = stop["attributes"]
            attributes["orchestration_v2.command_type"] = "thread.stop"
            other = {**stop, "attributes": {**attributes, "orchestration_v2.thread_id": "unrelated"}}
            (Path(tmp) / TRACE_NAME).write_text(json.dumps(other) + "\n" + json.dumps(stop) + "\n")
            state = {"threads": {"child": {"attempts": [{"from_run": "old-run"}]}}}
            audit = Mock()
            capture_dispatch_traces(tmp, state, audit)
            audit.assert_called_once()
            self.assertEqual(audit.call_args.args, ("t3_recovery_stop_span",))
            self.assertEqual(audit.call_args.kwargs["thread"], "child")
            self.assertIsNone(audit.call_args.kwargs["command"])
            self.assertNotIn("private", json.dumps(audit.call_args.kwargs))

    def test_only_allowlisted_metadata_is_retained(self):
        span = dispatch_span(trace_row())
        self.assertEqual(span["span_exit"], "Failure")
        self.assertEqual(span["span_started_ns"], 1797441979123456789)
        self.assertNotIn("private", json.dumps(span))
        self.assertIsNone(dispatch_span(trace_row(command="t3-usage-failover:not-our-command")))

    def test_receipt_span_correlates_command_when_rpc_span_lacks_attributes(self):
        name = "orchestrationV2.dispatch.withReceipt"
        span = dispatch_span(trace_row(name=name))
        self.assertEqual(span["span_name"], name)
        self.assertEqual(span["trace_id"], "a" * 32)
        self.assertTrue(span["command"].endswith(":switch"))
        self.assertNotIn("private", json.dumps(span))
        self.assertIsNone(dispatch_span(trace_row(name="orchestrationV2.EventSink.write")))

    def test_cursor_survives_rotation_and_defers_partial_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / TRACE_NAME
            second = trace_row("b" * 32)
            path.write_bytes(trace_row() + second[:-1])
            state = {}
            audit = Mock()
            capture_dispatch_traces(tmp, state, audit)
            self.assertEqual(audit.call_count, 1)
            with path.open("ab") as stream:
                stream.write(b"\n")
            path.rename(Path(tmp) / f"{TRACE_NAME}.1")
            path.write_bytes(trace_row("c" * 32))
            capture_dispatch_traces(tmp, state, audit)
            capture_dispatch_traces(tmp, state, audit)
            self.assertEqual([call.kwargs["trace_id"] for call in audit.call_args_list],
                             ["a" * 32, "b" * 32, "c" * 32])

    def test_missing_and_lost_trace_files_are_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = {"t3_trace_cursor": {"device": -1, "inode": -1, "offset": 1}}
            audit = Mock()
            capture_dispatch_traces(tmp, state, audit)
            capture_dispatch_traces(tmp, state, audit)
            path = Path(tmp) / TRACE_NAME
            path.write_bytes(trace_row())
            capture_dispatch_traces(tmp, state, audit)
            self.assertEqual([call.args[0] for call in audit.call_args_list],
                             ["t3_trace_unavailable", "t3_trace_available", "t3_trace_gap", "t3_rpc_span"])

    def test_gap_recovers_older_retained_segments_across_scan_limits(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / TRACE_NAME
            oldest = trace_row("a" * 32)
            (path.parent / f"{TRACE_NAME}.3").write_bytes(oldest)
            (path.parent / f"{TRACE_NAME}.2").write_bytes(trace_row("b" * 32))
            (path.parent / f"{TRACE_NAME}.1").write_bytes(trace_row("c" * 32))
            path.write_bytes(trace_row("d" * 32))
            state = {"t3_trace_cursor": {"device": -1, "inode": -1, "offset": 1}}
            audit = Mock()

            with patch("t3trace.SCAN_LIMIT", len(oldest)):
                capture_dispatch_traces(tmp, state, audit)
            self.assertEqual(audit.call_args_list[0].kwargs["retained_segments"], 4)
            self.assertEqual(audit.call_args_list[1].kwargs["trace_id"], "a" * 32)
            capture_dispatch_traces(tmp, state, audit)
            self.assertEqual([call.kwargs["trace_id"] for call in audit.call_args_list[1:]],
                             [letter * 32 for letter in "abcd"])
