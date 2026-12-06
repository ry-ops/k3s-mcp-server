"""Following logs: the since_time cursor and nanosecond timestamps."""

from types import SimpleNamespace as NS

import pytest

from k3s_mcp_server import api
from k3s_mcp_server.api import ApiCoverageMixin, _log_time_ns


def test_log_time_keeps_nanoseconds():
    a = _log_time_ns("2026-12-06T22:20:34.857123456Z")
    b = _log_time_ns("2026-12-06T22:20:34.857123457Z")
    assert b - a == 1
    assert _log_time_ns("2026-12-06T22:20:34Z") % 1_000_000_000 == 0
    assert _log_time_ns("2026-12-06T23:20:34.5+01:00") == _log_time_ns("2026-12-06T22:20:34.5Z")
    assert _log_time_ns("yesterday") is None


class _Logs:
    """A pod log that grows between reads."""

    def __init__(self, batches):
        self.batches, self.calls = batches, []

    def read_namespaced_pod_log(self, **kw):
        self.calls.append(kw)
        text = "\n".join(self.batches[0])
        if len(self.batches) > 1:
            self.batches.pop(0)
        return text


def _client(batches):
    m = ApiCoverageMixin()
    m.core_v1 = _Logs(batches)
    return m


L1 = "2026-12-06T22:00:00.000000001Z one"
L2 = "2026-12-06T22:00:00.000000002Z two"
L3 = "2026-12-06T22:00:01.5Z three"


async def test_since_time_returns_only_newer_lines():
    notes = api.collect_notes()
    m = _client([[L1, L2, L3]])
    out = await m.get_logs(pod_name="p", since_time="2026-12-06T22:00:00.000000001Z")
    assert out == "two\nthree"
    assert notes[-1].startswith("Newest line at 2026-12-06T22:00:01.5Z")
    assert m.core_v1.calls[0]["timestamps"] is True


async def test_follow_collects_new_lines_without_repeats(monkeypatch):
    api.collect_notes()
    now = [0.0]

    async def fake_sleep(s):  # time moves only while the code sleeps
        now[0] += s
    monkeypatch.setattr(api.asyncio, "sleep", fake_sleep)
    # Each read repeats what came before, as since_seconds overlaps
    m = _client([[L1], [L1, L2], [L1, L2, L3]])
    loop = NS(time=lambda: now[0])
    monkeypatch.setattr(api.asyncio, "get_running_loop", lambda: loop)
    out = await m.get_logs(pod_name="p", follow_seconds=3, timestamps=True)
    assert out.splitlines() == [L1, L2, L3]


async def test_cursor_reads_ignore_tail_lines():
    api.collect_notes()
    m = _client([[L1, L2, L3]])
    out = await m.get_logs(pod_name="p", tail_lines=1, since_time="2026-12-06T21:00:00Z")
    assert out == "one\ntwo\nthree"
    assert m.core_v1.calls[0]["tail_lines"] is None


async def test_follow_needs_one_pod():
    with pytest.raises(Exception, match="give pod_name"):
        await _client([[]]).get_logs(workload="deployment/web", follow_seconds=5)
    with pytest.raises(Exception, match="RFC 3339"):
        await _client([[]]).get_logs(pod_name="p", since_time="yesterday")
