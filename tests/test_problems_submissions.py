import pytest

from problems_service import submissions


def test_partial_score_aggregates_only_verified_case_statuses():
    spec = {"testcases": [{"index": 1}, {"index": 2}], "subtasks": [
        {"testcase_orders": [1], "points": 30},
        {"testcase_orders": [1, 2], "points": 70},
    ]}
    run = {"status": "wrong_answer", "testcase_results": [
        {"index": 1, "status": "accepted"}, {"index": 2, "status": "wrong_answer"},
    ]}
    assert submissions.points_for(spec, run) == 30
    with pytest.raises(ValueError):
        submissions.points_for(spec, {"status": "accepted"})
