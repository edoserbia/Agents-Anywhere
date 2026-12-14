from __future__ import annotations

from connector.runtimes.codex.sessions import reader


def test_source_size_prefers_the_thread_source_signature() -> None:
    assert reader._source_size_bytes("thread", {"size": 123}) == 123


def test_source_size_falls_back_to_the_rollout_file(monkeypatch, tmp_path) -> None:
    rollout = (
        tmp_path
        / "sessions"
        / "2026"
        / "12"
        / "14"
        / "rollout-2026-12-14T10-00-00-thread-1.jsonl"
    )
    rollout.parent.mkdir(parents=True)
    rollout.write_bytes(b'{"type":"event"}\n' * 10)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    reader._rollout_path.cache_clear()
    try:
        assert reader._source_size_bytes("thread-1", None) == rollout.stat().st_size
    finally:
        reader._rollout_path.cache_clear()


def test_timeline_sync_source_limit_is_bounded() -> None:
    assert reader.MAX_TIMELINE_SYNC_SOURCE_BYTES == 64 * 1024 * 1024
