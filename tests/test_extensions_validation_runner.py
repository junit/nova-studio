import hashlib
import json
from pathlib import Path
import time

import pytest

pytestmark = pytest.mark.slow

from core.agent import tools
from core.extensions import validation_runner as runner


def case(name="synthetic", arguments=None, expected=None):
    return {"name": name, "arguments": {} if arguments is None else arguments, "expected": expected}


@pytest.fixture
def workers(monkeypatch):
    """Observe created container sandbox executors and ensure every one is torn down."""
    original_factory = runner.create_sandbox_executor
    created = []

    def tracked_factory(*args, **kwargs):
        executor = original_factory(*args, **kwargs)
        created.append(executor)
        return executor

    monkeypatch.setattr(runner, "create_sandbox_executor", tracked_factory)
    yield created
    assert all(ex._closed and not ex._is_backend_alive() for ex in created)


@pytest.mark.parametrize("cases", [
    None, {}, [], [case(str(i)) for i in range(6)], [case("")], [case(" " * 3)],
    [case("n" * 65)], [case("same"), case("same")], [case(arguments=[])],
    [{"name": "missing", "arguments": {}}], [{**case(), "unexpected": True}],
    [case(expected=float("nan"))], [case(expected=float("inf"))],
    [case(expected={1: "coerced-key"})], [case(expected=(1, 2))],
    [case(expected=b"binary")], [case(arguments={"value": float("inf")})],
    [case(expected="x" * (32 * 1024))],
    [case(str(i), expected="x" * 27000) for i in range(5)],
])
def test_validate_cases_rejects_invalid_batches(cases):
    with pytest.raises(ValueError, match="^invalid_validation_cases$"):
        runner.validate_cases(cases)


def test_validate_cases_snapshots_and_rejects_cycles():
    original = [case("n" * 64, {"value": [False, 1, 1.5, None]}, {"nested": {"ok": True}})]
    validated = runner.validate_cases(original)
    assert validated == original
    validated[0]["arguments"]["value"].append("separate")
    assert original[0]["arguments"]["value"] == [False, 1, 1.5, None]
    cycle = []
    cycle.append(cycle)
    with pytest.raises(ValueError, match="^invalid_validation_cases$"):
        runner.validate_cases([case(expected=cycle)])


def test_run_uses_separate_spawn_workers_and_reaps_them(workers):
    code = """counter = 0
def execute(value):
    global counter
    counter += 1
    return {"counter": counter, "value": value}
"""
    report = runner.run_validation(code, [case("one", {"value": 1}, {"value": 1, "counter": 1}),
                                          case("two", {"value": 2}, {"counter": 1, "value": 2})])
    assert report["status"] == "passed"
    assert len(workers) == 2
    assert report["scope"] == "synthetic-only"
    assert all(item["error_code"] is None and item["duration_ms"] > 0 for item in report["cases"])
    assert all(len(item["actual_digest"]) == 64 for item in report["cases"])
    assert report["runtime"] == runner.runtime_fingerprint()


def test_async_and_legacy_description_are_supported(workers):
    report = runner.run_validation("async def execute(value):\n    return value + 1", [case(arguments={"value": 2}, expected=3)],
                                   schema={"value": "description only"})
    assert report["status"] == "passed"


def test_deep_finite_json_is_not_changed_by_the_rpc_transport(workers):
    expected = True
    for _ in range(40):
        expected = {"nested": [expected]}
    report = runner.run_validation("result = args['value']", [case(arguments={"value": expected}, expected=expected)])
    assert report["status"] == "passed"


def test_schema_validation_reports_invalid_arguments_without_details():
    report = runner.run_validation("def execute(value):\n    return value", [case("valid", {"value": 3}, 3),
                                                                          case("invalid", {"value": "SYNTHETIC-PRIVATE"}, 1)],
                                   schema={"type": "object", "properties": {"value": {"type": "integer"}}, "required": ["value"]},
                                   schema_format="json-schema-2020-12")
    assert [item["error_code"] for item in report["cases"]] == [None, "invalid_arguments"]
    assert "SYNTHETIC-PRIVATE" not in json.dumps(report)


def test_signature_errors_are_not_confused_with_errors_inside_the_function(workers):
    report = runner.run_validation("def execute(value):\n    return value + {}", [
        case("missing"), case("extra", {"value": 1, "extra": 2}), case("internal", {"value": 1}),
    ])
    assert [item["error_code"] for item in report["cases"]] == ["invalid_arguments", "invalid_arguments", "runtime_error"]


def test_json_equality_distinguishes_booleans_and_ignores_object_order(workers):
    report = runner.run_validation("result = args['value']", [
        case("bool-int", {"value": True}, 1),
        case("int-bool", {"value": 1}, True),
        case("nested", {"value": {"items": [False]}}, {"items": [0]}),
        case("number", {"value": 1.0}, 1),
        case("ordered", {"value": {"b": 2, "a": 1}}, {"a": 1, "b": 2}),
    ])
    assert [item["error_code"] for item in report["cases"]] == ["result_mismatch"] * 3 + [None, None]
    assert report["status"] == "failed"


def test_results_and_exception_messages_never_appear_in_reports_or_logs(capfd, workers):
    private = "SYNTHETIC-PRIVATE-PAYLOAD"
    report = runner.run_validation("print(args['value'])\nraise ValueError(args['value'])", [case(arguments={"value": private}, expected=private)])
    assert report["cases"][0]["error_code"] == "runtime_error"
    rendered = json.dumps(report)
    assert private not in rendered
    assert set(report["cases"][0]) == {"name", "status", "error_code", "duration_ms"}
    assert private not in "".join(capfd.readouterr())
    mismatch = runner.run_validation("result = args['value']", [case(arguments={"value": private}, expected="SYNTHETIC-EXPECTED")])
    assert mismatch["cases"][0]["error_code"] == "result_mismatch"
    assert mismatch["cases"][0]["actual_digest"] == hashlib.sha256(json.dumps(private).encode()).hexdigest()
    assert private not in json.dumps(mismatch)
    assert "SYNTHETIC-EXPECTED" not in json.dumps(mismatch)


def test_unsupported_outputs_are_checked_before_lossy_ipc_conversion(workers):
    code = """def execute(kind):
    if kind == 'tuple': return (1, 2)
    if kind == 'bytes': return b'binary'
    if kind == 'keys': return {1: 'value'}
    if kind == 'set': return {1, 2}
    return float('nan')
"""
    report = runner.run_validation(code, [case(kind, {"kind": kind}) for kind in ["tuple", "bytes", "keys", "set", "nan"]])
    assert [item["error_code"] for item in report["cases"]] == ["unsupported_result"] * 5
    assert all("actual_digest" not in item for item in report["cases"])


def test_oversized_and_cyclic_outputs_are_unsupported(workers):
    code = """def execute(kind):
    if kind == 'size': return 'x' * 40000
    value = []
    value.append(value)
    return value
"""
    report = runner.run_validation(code, [case(kind, {"kind": kind}) for kind in ["size", "cycle"]])
    assert [item["error_code"] for item in report["cases"]] == ["unsupported_result"] * 2


def test_no_host_file_or_cloud_capabilities_are_injected(tmp_path, workers):
    outside = tmp_path / "synthetic-host.txt"
    outside.write_text("SYNTHETIC-HOST-CONTENT")
    code = """def execute(kind, path):
    if kind == 'read': return open(path).read()
    if kind == 'write': return open(path, 'w').write('changed')
    if kind == 'rpc': return cloud_call('synthetic', {})
    if kind == 'client': return tim_client.call('synthetic', {})
    return search_apis('synthetic')
"""
    report = runner.run_validation(code, [case(kind, {"kind": kind, "path": str(outside)})
                                          for kind in ["read", "write", "rpc", "client", "search"]])
    assert [item["error_code"] for item in report["cases"]] == ["runtime_error"] * 5
    assert outside.read_text() == "SYNTHETIC-HOST-CONTENT"
    assert "SYNTHETIC-HOST-CONTENT" not in json.dumps(report)


def test_ast_rejects_network_host_and_reflection_before_spawning(workers):
    syntax_report = runner.run_validation("def broken(:", [case()])
    assert syntax_report["cases"][0]["error_code"] == "invalid_code"
    assert workers == []

    for code in (
        "import socket\nresult = socket.socket().connect(('1.1.1.1', 80))",
        "result = open('/etc/shadow').read()",
    ):
        report = runner.run_validation(code, [case()])
        assert report["cases"][0]["error_code"] == "runtime_error"


def test_timeout_terminates_worker_and_escalates_to_kill(monkeypatch, workers):
    monkeypatch.setattr(runner, "_CASE_TIMEOUT_SECONDS", 1.5)
    started = time.monotonic()
    report = runner.run_validation("import time\ntime.sleep(30)", [case()])
    assert report["cases"][0]["error_code"] == "timeout"
    assert len(workers) == 1
    assert time.monotonic() - started < 6


def test_total_budget_marks_unstarted_cases_without_spawning_them(monkeypatch, workers):
    monkeypatch.setattr(runner, "_TOTAL_TIMEOUT_SECONDS", 0.5)
    report = runner.run_validation("import time\ntime.sleep(30)", [case("first"), case("second")])
    assert [item["error_code"] for item in report["cases"]] == ["timeout", "timeout"]
    assert len(workers) == 1
    assert report["cases"][1]["duration_ms"] == 0


def test_cancellation_stops_a_real_worker_and_marks_remaining_cases(workers):
    spawned_at = None

    def cancelled():
        nonlocal spawned_at
        if workers and spawned_at is None:
            spawned_at = time.monotonic()
        return spawned_at is not None and time.monotonic() - spawned_at > 0.4

    report = runner.run_validation("import time\ntime.sleep(30)", [case("running"), case("pending")], cancelled=cancelled)
    assert report["status"] == "cancelled"
    assert [item["error_code"] for item in report["cases"]] == ["cancelled", "cancelled"]
    assert len(workers) == 1


def test_cancelled_before_start_and_broken_callbacks_fail_closed(workers):
    assert runner.run_validation("result = 1", [case()], cancelled=lambda: True)["status"] == "cancelled"

    def broken():
        raise RuntimeError("SYNTHETIC-PRIVATE-CANCELLATION")

    report = runner.run_validation("result = 1", [case()], cancelled=broken)
    assert report["cases"][0]["error_code"] == "runtime_error"
    assert "SYNTHETIC-PRIVATE" not in json.dumps(report)
    assert workers == []


def test_any_rpc_request_is_denied_even_if_worker_would_recover(workers):
    report = runner.run_validation("result = cloud_call('x', {})", [case()])
    assert report["cases"][0]["error_code"] == "runtime_error"
    assert len(workers) == 1
    with pytest.raises(PermissionError):
        workers[0]._closed = False
        try:
            workers[0]._dispatch_capability({"kind": "tool_call", "name": "cloud_call", "args": [], "kwargs": {}})
        finally:
            workers[0]._closed = True


def test_startup_error_closes_pipes_and_has_no_exception_details(monkeypatch):
    def fail_start(*args, **kwargs):
        raise RuntimeError("SYNTHETIC-PRIVATE-STARTUP")

    monkeypatch.setattr(runner, "create_sandbox_executor", fail_start)
    report = runner.run_validation("result = 1", [case(expected=1)])
    assert report["cases"][0]["error_code"] == "runtime_error"
    assert "SYNTHETIC-PRIVATE" not in json.dumps(report)


def test_fingerprint_covers_actual_tools_source_and_live_allowlists(monkeypatch):
    original = runner.runtime_fingerprint()
    assert original["sandbox"] == "container-sandbox-no-capabilities-v2"
    assert original["python"] and original["implementation"]
    assert len(original["policy_digest"]) == 64
    monkeypatch.setenv("NOVA_STUDIO_SANDBOX_IMAGE", "custom-sandbox:v2")
    changed = runner.runtime_fingerprint()
    assert changed["policy_digest"] != original["policy_digest"]
    actual_read = Path.read_bytes

    def changed_source(path):
        data = actual_read(path)
        return data + b"\n# synthetic policy source change\n" if path == Path(tools.__file__) else data

    monkeypatch.setattr(Path, "read_bytes", changed_source)
    assert runner.runtime_fingerprint()["policy_digest"] != changed["policy_digest"]
