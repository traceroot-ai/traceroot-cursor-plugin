import json
import time

import pytest

from traceroot_cursor import state


def test_old_state_file_still_loads(isolated):
    """A state.json written before last_turn_index existed must keep its sent keys."""
    d = state.STATE_ROOT / "c1"
    d.mkdir(parents=True)
    (d / "state.json").write_text(
        json.dumps({"emitted_keys": ["g1"], "git_repo": "o/r", "git_ref": "abc"})
    )

    st = state.load_state("c1")

    assert st == state.ConversationState(
        emitted_keys=["g1"], last_turn_index=-1, git_repo="o/r", git_ref="abc"
    )


def pending(key, stop_ns, cid="c1"):
    return {"conversation_id": cid, "key": key, "stop_ns": stop_ns}


def test_pending_kept_until_ttl(isolated):
    now = time.time_ns()
    state.save_pending("c1", "old", pending("old", now - state.EVENT_TTL_NS))
    state.save_pending("c1", "new", pending("new", now - state.EVENT_TTL_NS + 10**9))

    assert [r["key"] for r in state.list_pending(now)] == ["new"]
    assert not state.has_pending("c1", "old")


def test_pending_capped_oldest_dropped(isolated, monkeypatch):
    """Offline for days: the store must not grow without end."""
    monkeypatch.setattr(state, "PENDING_MAX", 2)
    now = time.time_ns()
    dropped = [state.save_pending("c1", f"k{n}", pending(f"k{n}", now + n)) for n in range(3)]

    assert (dropped, [r["key"] for r in state.list_pending(now)]) == (
        [[], [], ["k0"]],
        ["k1", "k2"],
    )


def test_pending_listed_oldest_first_across_conversations(isolated):
    now = time.time_ns()
    state.save_pending("c2", "b", pending("b", now + 2, "c2"))
    state.save_pending("c1", "a", pending("a", now + 1))

    assert [r["key"] for r in state.list_pending(now)] == ["a", "b"]


def test_unreadable_pending_file_dropped(isolated):
    state.save_pending("c1", "k", pending("k", time.time_ns()))
    next((isolated / "state").glob("*/pending/*.json")).write_text("{not json")

    assert (state.list_pending(), state.has_pending("c1", "k")) == ([], False)


def test_pending_key_matched_exactly(isolated):
    """Key "1" must not find or delete the file of key "turn-1"."""
    now = time.time_ns()
    state.save_pending("c1", "turn-1", pending("turn-1", now))

    state.drop_pending("c1", "1")

    assert (state.has_pending("c1", "1"), [r["key"] for r in state.list_pending(now)]) == (
        False,
        ["turn-1"],
    )


def test_requeue_moves_turn_to_back(isolated):
    now = time.time_ns()
    state.save_pending("c1", "a", pending("a", now + 1))
    state.save_pending("c1", "b", pending("b", now + 2))

    state.requeue_pending("c1", "a", now + 3)

    assert [r["key"] for r in state.list_pending(now)] == ["b", "a"]


@pytest.fixture
def stray(isolated):
    """A file a user dropped in a conversation's pending/ dir, with no "-" in its name."""
    state.save_pending("c1", "k0", pending("k0", time.time_ns()))
    file = state.STATE_ROOT / "c1" / "pending" / "notes.json"
    file.write_text("{}")
    return file


def test_stray_pending_file_skipped_by_lookups(stray):
    """A file with no "-" in its name must not crash the stop hook's pending checks."""
    state.drop_pending("c1", "k0")

    assert (state.has_pending("c1", "k0"), state.has_pending("c1", "notes")) == (False, False)


def test_stray_pending_file_survives_cap_drop(isolated, stray, monkeypatch):
    """The cap drops old turns only, never a file that is not a turn."""
    monkeypatch.setattr(state, "PENDING_MAX", 1)
    now = time.time_ns()

    dropped = [state.save_pending("c1", f"k{n}", pending(f"k{n}", now + n)) for n in (1, 2)]

    assert (dropped, stray.exists()) == ([["k0"], ["k1"]], True)
