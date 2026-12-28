import json
import time

import pytest

from traceroot_cursor import adapter


@pytest.mark.parametrize("terminal", ["stop", "sessionEnd", "recovery"])
@pytest.mark.parametrize("other_turns, accepted", [(19, True), (20, False)])
def test_sealing_preserves_combined_capture_budget(tmp_path, terminal, other_turns, accepted):
    config_path = tmp_path / "config.json"
    config_path.write_text(
        json.dumps({"enabled": True, "host_url": "https://example.invalid", "api_key": "test-only"})
    )
    config_path.chmod(0o600)
    config = adapter.read_config(tmp_path)
    now = time.time()
    namespace, session, generation = "a" * 32, "s" * 256, "target"
    identity = adapter.digest(json.dumps([namespace, session, generation]))

    def observe(kind, **fields):
        return adapter.observation({"hook_event_name": kind, **fields}, config)

    events = [observe("beforeSubmitPrompt", prompt="small")]
    events += [observe("preToolUse", tool_use_id=str(i), tool_name="Shell") for i in range(1000)]
    updated = now
    if terminal == "recovery":
        updated -= adapter.DAY + 2
        for event in events:
            event["time"] -= (adapter.DAY + 2) * 1_000_000_000
    padding = [observe("beforeSubmitPrompt", prompt="p")]
    padding += [observe("afterAgentResponse", text="x" * 16000) for _ in range(64)]
    raw_padding = json.dumps(padding, ensure_ascii=False)
    assert len(raw_padding.encode()) < 1024 * 1024
    with adapter.state(tmp_path) as db:
        db.execute("insert into metadata values ('namespace',?)", (namespace,))
        db.execute(
            "insert into turns values (?,?,?,?,?)",
            (identity, session, config["binding"], json.dumps(events), updated),
        )
        for index in range(other_turns):
            db.execute(
                "insert into turns values (?,?,?,?,?)",
                (
                    adapter.digest("padding" + str(index)),
                    "padding" + str(index),
                    config["binding"],
                    raw_padding,
                    now,
                ),
            )
        before = db.execute("select sum(length(cast(events as blob))) from turns").fetchone()[0]
        assert before < 20 * 1024 * 1024

    if terminal == "recovery":
        with adapter.state(tmp_path) as db:
            adapter.recover(db, config, now)
    else:
        adapter.record(
            tmp_path,
            {
                "hook_event_name": terminal,
                "conversation_id": session,
                "generation_id": generation,
                "status": "completed",
            },
        )

    with adapter.state(tmp_path) as db:
        open_bytes = db.execute(
            "select coalesce(sum(length(cast(events as blob))),0) from turns"
        ).fetchone()[0]
        queued_bytes, batches = db.execute(
            "select coalesce(sum(length(payload)),0),count(*) from batches"
        ).fetchone()
        assert open_bytes + queued_bytes <= 20 * 1024 * 1024
        assert batches == int(accepted)
        assert db.execute("select count(*) from turns").fetchone()[0] == other_turns
        assert db.execute("select count(*) from terminal where id=?", (identity,)).fetchone()[0] == 1
        assert dict(db.execute("select reason,count from diagnostics")) == (
            {} if accepted else {"queue_limit": 1}
        )
