"""Item 3: job results are stored (bounded, JSON-safe) and sent in webhooks."""

import json
import math

import pytest
from db.models.execution import Execution, ExecutionStatus
from db.models.webhook_delivery import WebhookDelivery
from utils.results import serialize_result


class TestSerializeResult:
    def test_small_results_pass_through(self):
        value = {"expression": "2+3", "result": 5, "nested": [1, 2.5, None, True, "x"]}
        assert serialize_result(value) == value

    def test_none_stays_none(self):
        assert serialize_result(None) is None

    @pytest.mark.parametrize("value,expected", [
        (math.inf, "inf"), (-math.inf, "-inf"), (math.nan, "nan"),
        (2**60, str(2**60)), (-(2**60), str(-(2**60))),
        ((1, 2), [1, 2]),
        ({1: "a"}, {"1": "a"}),
        (b"raw", "b'raw'"),
    ])
    def test_values_json_cannot_hold_are_made_safe(self, value, expected):
        out = serialize_result({"v": value})["v"]
        assert out == expected
        json.dumps(out, allow_nan=False)  # always valid JSON

    def test_large_result_is_truncated_with_marker(self):
        big = {"body": "x" * 50_000}
        out = serialize_result(big, max_bytes=1000)
        assert out["truncated"] is True
        assert out["size_bytes"] > 50_000
        assert len(json.dumps(out).encode()) <= 1000

    def test_truncation_never_splits_a_utf8_character(self):
        out = serialize_result({"t": "€" * 5000}, max_bytes=1000)
        out["preview"].encode("utf-8")  # valid text
        assert "�" not in out["preview"]

    def test_default_limit_comes_from_config(self, monkeypatch):
        import config
        monkeypatch.setattr(config, "RESULT_MAX_BYTES", 300)
        assert serialize_result({"b": "y" * 1000})["truncated"] is True

    def test_very_deep_nesting_is_bounded(self):
        deep = cur = {}
        for _ in range(100):
            cur["n"] = {}
            cur = cur["n"]
        json.dumps(serialize_result(deep))  # no RecursionError, valid JSON


class TestWorkerStoresResult:
    def _run(self, db, job, fake_redis, effect, exec_id):
        from unittest.mock import patch

        from worker.worker import process_execution
        db.add(Execution(job_id=job.id, execution_id=exec_id, status=ExecutionStatus.PENDING, attempt=1))
        db.commit()
        with patch("worker.worker.is_rate_limited", return_value=False), \
             patch("worker.worker.execute_job", side_effect=effect):
            process_execution(db, fake_redis, exec_id)
        return db.query(Execution).filter_by(execution_id=exec_id).one()

    def test_success_stores_result_in_the_same_commit(self, db, sample_job, fake_redis):
        ex = self._run(db, sample_job, fake_redis, lambda job: {"expression": "2+3", "result": 5}, "res-ok")
        assert ex.status == ExecutionStatus.SUCCESS
        assert ex.result == {"expression": "2+3", "result": 5}

    def test_failure_stores_no_result(self, db, sample_job, fake_redis):
        def boom(job):
            raise RuntimeError("nope")
        ex = self._run(db, sample_job, fake_redis, boom, "res-fail")
        assert ex.status == ExecutionStatus.PENDING  # retry scheduled
        assert ex.result is None and ex.error == "nope"

    def test_unsafe_result_does_not_break_the_success_write(self, db, sample_job, fake_redis):
        ex = self._run(db, sample_job, fake_redis, lambda job: {"result": math.inf}, "res-inf")
        assert ex.status == ExecutionStatus.SUCCESS
        assert ex.result == {"result": "inf"}

    def test_real_math_job_end_to_end(self, db, fake_redis):
        from unittest.mock import patch

        from db.models.job import Job
        from worker.worker import process_execution
        job = Job(user_id=1, name="m", task_type="math", payload={"expression": "2+3"}, priority="MEDIUM")
        db.add(job)
        db.commit()
        db.add(Execution(job_id=job.id, execution_id="res-math", status=ExecutionStatus.PENDING, attempt=1))
        db.commit()
        with patch("worker.worker.is_rate_limited", return_value=False):
            process_execution(db, fake_redis, "res-math")
        ex = db.query(Execution).filter_by(execution_id="res-math").one()
        assert ex.result["result"] == 5


class TestWebhookCarriesBoundedResult:
    def test_webhook_payload_uses_the_same_bounded_result(self, db, monkeypatch):
        import config
        from db.models.job import Job
        from services.webhook_service import create_webhook_delivery

        monkeypatch.setattr(config, "RESULT_MAX_BYTES", 500)
        job = Job(user_id=1, name="w", task_type="math", payload={"expression": "1"},
                  webhook_url="https://hooks.example.com/x")
        db.add(job)
        db.commit()
        ex = Execution(job_id=job.id, execution_id="wh-res", status=ExecutionStatus.SUCCESS, attempt=1)
        db.add(ex)
        db.commit()
        create_webhook_delivery(db, job, ex, result_data={"body": "z" * 10_000, "n": math.nan})
        db.commit()
        payload = json.loads(db.query(WebhookDelivery).one().payload)
        assert payload["result"]["truncated"] is True
