"""Workspace attribution and launch notes that travel with a door."""

from datetime import datetime
import json

import pytest

from hamutay import heartbeat
from hamutay.anthropic_direct import KEY_ENV, WORKSPACE_ENV
from hamutay.heartbeat import HeartbeatLoop


MODEL = "claude-haiku-4-5"
WORKSPACE = "wrkspc_new"
SECRET = "fake-anthropic-key-should-never-be-logged"


@pytest.fixture(autouse=True)
def reset_launch_log():
    HeartbeatLoop._launch_log = None
    yield
    HeartbeatLoop._launch_log = None


@pytest.fixture
def workspace(monkeypatch):
    monkeypatch.setenv(KEY_ENV, SECRET)
    monkeypatch.setenv(WORKSPACE_ENV, WORKSPACE)


@pytest.fixture
def offline_launch(monkeypatch):
    monkeypatch.setattr(heartbeat, "source_note", lambda root: "source: offline")

    def forbidden(*args, **kwargs):
        pytest.fail("launch attempted provider access")

    # Hosted backends probe for llama-server properties while building policy.
    monkeypatch.setattr("hamutay.taste_open._default_http", lambda *args, **kwargs: {})
    monkeypatch.setattr("hamutay.anthropic_direct.anthropic_client_from_env", forbidden)


def _args(tmp_path, provider=None):
    argv = [
        "--log-path", str(tmp_path / "session.jsonl"),
        "--project-root", str(tmp_path), "--no-persist",
        "--api-key", "fake-openai-compatible-key",
    ]
    if provider is not None:
        argv += ["--provider", provider, "--model", MODEL]
    return heartbeat.build_parser().parse_args(argv)


def _record_launch(tmp_path, provider, workspace_id):
    launch = {"model": MODEL, "provider": provider, "tools": True}
    if workspace_id is not None:
        launch["anthropic_workspace_id"] = workspace_id
    (tmp_path / "session.jsonl").write_text(json.dumps({
        "cycle": 1, "state": {"cycle": 1}, "model": MODEL,
        "launch": launch, "wake_mode": "natural",
    }) + "\n")


@pytest.mark.parametrize("provider", ["anthropic", "openai", "openrouter"])
def test_launch_records_workspace_for_anthropic_only(
    tmp_path, capsys, workspace, offline_launch, provider,
):
    _, _, config = heartbeat.build_session(_args(tmp_path, provider))

    assert config["provider"] == provider
    output = capsys.readouterr().out
    launch_log = (tmp_path / "launches.jsonl").read_text()
    if provider == "anthropic":
        assert config["anthropic_workspace_id"] == WORKSPACE
        workspace_note = f"anthropic-direct: key {KEY_ENV}, workspace {WORKSPACE};"
        assert workspace_note in output
        assert workspace_note in launch_log
    else:
        assert "anthropic_workspace_id" not in config
    assert SECRET not in json.dumps(config)
    assert SECRET not in output
    assert SECRET not in launch_log


@pytest.mark.parametrize(("provider", "old", "expected"), [
    ("anthropic", "wrkspc_previous", f"WORKSPACE CHANGE: wrkspc_previous -> {WORKSPACE}"),
    ("anthropic", None, f"WORKSPACE CHANGE: none recorded -> {WORKSPACE}"),
    ("anthropic", WORKSPACE, None),
    ("openrouter", None, None),
])
def test_resolve_launch_compares_only_inherited_anthropic_workspace(
    tmp_path, workspace, provider, old, expected,
):
    _record_launch(tmp_path, provider, old)
    args = _args(tmp_path, "anthropic" if provider != "anthropic" else None)

    launch, notes = heartbeat.resolve_heartbeat_launch(args)

    assert launch["provider"] == "anthropic"
    changes = [note for note in notes if note.startswith("WORKSPACE CHANGE:")]
    assert changes == ([expected] if expected else [])


def test_build_session_prints_and_persists_loud_workspace_change(
    tmp_path, capsys, workspace, offline_launch,
):
    _record_launch(tmp_path, "anthropic", "wrkspc_previous")

    heartbeat.build_session(_args(tmp_path))

    expected = f"!!! WORKSPACE CHANGE: wrkspc_previous -> {WORKSPACE}"
    for lines in (
        capsys.readouterr().out.splitlines(),
        (tmp_path / "launches.jsonl").read_text().splitlines(),
    ):
        changes = [row["note"] for row in map(json.loads, lines)
                   if "WORKSPACE CHANGE:" in row.get("note", "")]
        assert changes == [expected]


def test_launch_log_appends_one_line_per_note_with_a_fresh_id_per_launch(tmp_path):
    first = HeartbeatLoop.open_launch_log(tmp_path)
    HeartbeatLoop._emit({"heartbeat": "launch", "note": "source note"})
    HeartbeatLoop._emit({"heartbeat": "capabilities", "note": "capability profile"})
    HeartbeatLoop._emit({"heartbeat": "quiet", "note": "routine poll"})

    second = HeartbeatLoop.open_launch_log(tmp_path)
    HeartbeatLoop._emit({"heartbeat": "launch", "note": "source note"})
    HeartbeatLoop._emit({"heartbeat": "capabilities", "note": "new profile"})

    lines = (tmp_path / "launches.jsonl").read_text().splitlines()
    rows = [json.loads(line) for line in lines]
    assert first != second
    assert [(row["launch_id"], row["heartbeat"], row["note"]) for row in rows] == [
        (first, "launch", "source note"),
        (first, "capabilities", "capability profile"),
        (second, "launch", "source note"),
        (second, "capabilities", "new profile"),
    ]
    assert all(datetime.fromisoformat(row["created_at"]).utcoffset() is not None
               for row in rows)


def test_unwritable_launch_log_reports_failure_and_keeps_emitting(tmp_path, capsys):
    # A regular file in the directory's place also fails when tests run as root.
    blocked = tmp_path / "blocked"
    blocked.touch()
    HeartbeatLoop.open_launch_log(blocked)

    HeartbeatLoop._emit({"heartbeat": "launch", "note": "still starting"})

    original, warning = map(json.loads, capsys.readouterr().out.splitlines())
    assert original["note"] == "still starting"
    assert warning["note"].startswith("!!! ")
    assert str(blocked / "launches.jsonl") in warning["note"]
