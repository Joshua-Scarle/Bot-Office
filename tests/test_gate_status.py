"""1.2.2: AWS/review watch status is success only with an explicit rc=0."""
from pathlib import Path

from botoffice import gate_status


def test_review_done_or_aws_done_is_success_only_with_rc_zero():
    assert gate_status.parse_watch_text("REVIEW_DONE rc=0") == "success"
    assert gate_status.parse_watch_text("AWS_DONE rc=0 2026-12-06T13:08:12Z") == "success"
    assert gate_status.parse_watch_text("REVIEW_DONE rc=1") == "failure"
    assert gate_status.parse_watch_text("AWS_DONE rc=127") == "failure"
    assert gate_status.parse_watch_text("AWS_DONE rc=3") == "failure"
    # a bare DONE line (the old watch pattern) is never success
    assert gate_status.parse_watch_text("REVIEW_DONE") == "failure"
    assert gate_status.parse_watch_text("AWS_DONE") == "failure"
    assert gate_status.parse_watch_text("REVIEW_DONE rc=1\nAWS_DONE rc=0") == "failure"


def test_missing_done_line_is_in_progress():
    assert gate_status.parse_watch_text("") == "in_progress"
    assert gate_status.parse_watch_text("launched bo-ship-s0b\nrunning pytest") == "in_progress"


def test_live_behind_candidate_versions_and_shas():
    assert gate_status.live_behind_candidate("1.1.3", "1.1.4")
    assert gate_status.live_behind_candidate("v1.1.3", "1.1.4")
    assert not gate_status.live_behind_candidate("1.1.4", "1.1.4")
    assert not gate_status.live_behind_candidate("1.1.4", "1.1.3")
    assert gate_status.live_behind_candidate("0def2ed", "d719a74")
    assert not gate_status.live_behind_candidate("0def2ed", "0def2ed")
    assert not gate_status.live_behind_candidate(None, "1.1.4")
    assert not gate_status.live_behind_candidate("1.1.3", None)


def test_workspace_blocks_on_failed_or_unfinished_gate_or_live_behind(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    assert not gate_status.workspace_blocks_nothing_new(empty)

    failed = tmp_path / "failed"
    failed.mkdir()
    (failed / "AWS-STATUS.log").write_text("AWS_DONE rc=1 2026-12-06T13:08:12Z\n")
    assert gate_status.workspace_blocks_nothing_new(failed)

    review = tmp_path / "review"
    review.mkdir()
    (review / "REVIEW-STATUS.log").write_text("REVIEW_DONE\n")  # no rc: not success
    assert gate_status.workspace_blocks_nothing_new(review)

    running = tmp_path / "running"
    running.mkdir()
    (running / "AWS-STATUS2.log").write_text("uploaded source\n")
    assert gate_status.workspace_blocks_nothing_new(running)

    ok = tmp_path / "ok"
    ok.mkdir()
    (ok / "AWS-STATUS.log").write_text("AWS_DONE rc=0\n")
    (ok / "REVIEW-STATUS.log").write_text("REVIEW_DONE rc=0\n")
    assert not gate_status.workspace_blocks_nothing_new(ok)

    behind = tmp_path / "behind"
    behind.mkdir()
    (behind / "AWS-STATUS.log").write_text("AWS_DONE rc=0\n")
    (behind / "LIVE").write_text("0def2ed\n")
    (behind / "CANDIDATE").write_text("d719a74\n")
    assert gate_status.workspace_blocks_nothing_new(behind)
    assert gate_status.workspace_blocks_nothing_new(ok, live="1.1.3", candidate="1.1.4")
    assert not gate_status.workspace_blocks_nothing_new(ok, live="1.1.4", candidate="1.1.4")


def test_sha_pairs_are_compared_before_versions():
    # review finding: "9abcdef" vs "1abcdef" read as versions 9 and 1 and so "not behind"
    assert gate_status.live_behind_candidate("9abcdef", "1abcdef")
    assert gate_status.live_behind_candidate("1abcdef", "9abcdef")
    assert gate_status.live_behind_candidate("117220d", "9ff39b4")
    assert not gate_status.live_behind_candidate("9ABCDEF", "9abcdef")


def test_versions_must_match_the_whole_string():
    assert gate_status.live_behind_candidate("1.2.1", "1.2.2")
    assert not gate_status.live_behind_candidate("1.2.10", "1.2.9")
    # a partial version is not a version: compared as plain text (unequal = behind)
    assert gate_status.live_behind_candidate("1.2.2-rc1", "1.2.2")
    assert gate_status.live_behind_candidate("2abc", "1.2.2")


def test_rc_must_be_a_complete_integer():
    assert gate_status.parse_watch_text("AWS_DONE rc=0.1") == "failure"
    assert gate_status.parse_watch_text("AWS_DONE rc=0oops") == "failure"
    assert gate_status.parse_watch_text("REVIEW_DONE rc=10x") == "failure"
    assert gate_status.parse_watch_text("REVIEW_DONE rc=0x0") == "failure"
    assert gate_status.parse_watch_text("AWS_DONE rc=0.") == "success"
    assert gate_status.parse_watch_text("AWS_DONE rc=0, all green") == "success"
    assert gate_status.parse_watch_text("AWS_DONE rc=0\n") == "success"


def test_workspace_with_unequal_sha_files_blocks(tmp_path):
    (tmp_path / "AWS-STATUS.log").write_text("AWS_DONE rc=0\n")
    (tmp_path / "LIVE_SHA").write_text("9abcdef\n")
    (tmp_path / "CANDIDATE_SHA").write_text("1abcdef\n")
    assert gate_status.workspace_blocks_nothing_new(tmp_path)
    (tmp_path / "CANDIDATE_SHA").write_text("9abcdef\n")
    assert not gate_status.workspace_blocks_nothing_new(tmp_path)
    (tmp_path / "AWS-STATUS.log").write_text("AWS_DONE rc=0oops\n")
    assert gate_status.workspace_blocks_nothing_new(tmp_path)


# ---- 1.2.3: review fixes on the 1.2.2 gate check ----

def test_the_last_result_line_of_each_gate_wins():
    assert gate_status.parse_watch_text("REVIEW_DONE rc=1\nretrying\nREVIEW_DONE rc=0\n") == "success"
    assert gate_status.parse_watch_text("REVIEW_DONE rc=0\nREVIEW_DONE rc=2\n") == "failure"
    # two gates: each one's last line counts, and both must be green
    assert gate_status.parse_watch_text("AWS_DONE rc=1\nREVIEW_DONE rc=0\nAWS_DONE rc=0\n") == "success"
    assert gate_status.parse_watch_text("REVIEW_DONE rc=1\nAWS_DONE rc=0") == "failure"


def test_only_a_line_that_starts_with_the_marker_is_a_result():
    assert gate_status.parse_watch_text("usage: write AWS_DONE rc=<n> when finished\n") == "in_progress"
    assert gate_status.parse_watch_text("  AWS_DONE rc=0\n") == "success"
    assert gate_status.parse_watch_text("[2026-12-11 15:02] AWS_DONE rc=0\n") == "success"


def test_the_reason_names_the_file_and_the_walk_is_bounded(tmp_path, monkeypatch):
    deep = tmp_path / "a" / "b"
    deep.mkdir(parents=True)
    (deep / "REVIEW-STATUS.log").write_text("REVIEW_DONE rc=1\n")
    assert "REVIEW-STATUS.log shows a failed gate" in gate_status.blocking_reason(tmp_path)
    monkeypatch.setattr(gate_status, "MAX_DEPTH", 1)  # two levels down is past the cap
    assert gate_status.blocking_reason(tmp_path) is None
    monkeypatch.setattr(gate_status, "MAX_DEPTH", 4)
    monkeypatch.setattr(gate_status, "MAX_ENTRIES", 1)
    assert gate_status.blocking_reason(tmp_path) is None


def test_links_and_fifos_are_never_followed_or_opened(tmp_path):
    import os
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "AWS-STATUS.log").write_text("AWS_DONE rc=1\n")
    work = tmp_path / "work"
    work.mkdir()
    (work / "linked").symlink_to(outside, target_is_directory=True)
    (work / "REVIEW-STATUS.log").symlink_to(outside / "AWS-STATUS.log")
    os.mkfifo(work / "AWS-STATUS")
    assert gate_status.blocking_reason(work) is None


def test_only_the_tail_of_a_big_status_file_is_read(tmp_path, monkeypatch):
    monkeypatch.setattr(gate_status, "MAX_READ_BYTES", 64)
    path = tmp_path / "AWS-STATUS.log"
    path.write_text("AWS_DONE rc=1\n" + "x" * 500 + "\nAWS_DONE rc=0\n")
    assert gate_status.parse_status_file(path) == "success"
