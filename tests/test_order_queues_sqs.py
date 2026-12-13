"""SqsQueue against an SQS API emulator (moto): the semantics the pipeline relies on.

Visibility timeout, ApproximateReceiveCount, deletion and the redrive policy that moves a
message to the dead-letter queue after 3 receives - plus the publisher and a worker running
on top of it.
"""

import json

import boto3
import pytest
from moto import mock_aws

from app.orders.queues import SqsQueue


@pytest.fixture()
def queues():
    with mock_aws():
        client = boto3.client("sqs", region_name="us-east-1")
        dlq = client.create_queue(QueueName="payment-success-dlq")["QueueUrl"]
        arn = client.get_queue_attributes(QueueUrl=dlq, AttributeNames=["QueueArn"])["Attributes"]["QueueArn"]
        main = client.create_queue(QueueName="payment-success", Attributes={
            "VisibilityTimeout": "0",  # failed messages come straight back, so the test needs no sleeps
            "RedrivePolicy": json.dumps({"deadLetterTargetArn": arn, "maxReceiveCount": "3"}),
        })["QueueUrl"]
        yield SqsQueue(main, client, wait_seconds=0), SqsQueue(dlq, client, wait_seconds=0)


def test_send_receive_delete(queues):
    queue, _ = queues
    assert queue.send_batch([{"order_id": "a"}, {"order_id": "b"}]) == 2
    messages = queue.receive(10)
    assert sorted(m.body["order_id"] for m in messages) == ["a", "b"]
    assert all(m.receive_count == 1 for m in messages)
    for m in messages:
        queue.delete(m.receipt)
    assert queue.receive(10) == []
    assert queue.approximate_counts() == (0, 0)


def test_message_not_deleted_goes_to_dlq_after_three_receives(queues):
    queue, dlq = queues
    queue.send_batch([{"order_id": "x"}])
    counts = [queue.receive(1)[0].receive_count for _ in range(3)]  # the handler failed 3 times
    assert counts == [1, 2, 3]
    assert queue.receive(1) == []  # the 4th receive moves it to the dead-letter queue instead
    assert [m.body for m in dlq.receive(10)] == [{"order_id": "x"}]


def test_worker_on_sqs_deletes_only_after_success(queues):
    from app.orders.service import run_worker_once

    queue, dlq = queues
    queue.send_batch([{"order_id": "ok"}, {"order_id": "bad"}])

    class NoDb:
        def rollback(self):
            pass

        def close(self):
            pass

    def handler(db, body):
        if body["order_id"] == "bad":
            raise RuntimeError("provider down")
        return "sent"

    totals = {}
    for _ in range(4):
        for outcome, n in run_worker_once(NoDb, queue, handler).items():
            totals[outcome] = totals.get(outcome, 0) + n
    assert totals == {"sent": 1, "failed": 3}
    assert [m.body["order_id"] for m in dlq.receive(10)] == ["bad"]


class _PartialFailureClient:
    def __init__(self, failures):
        self.failures = list(failures)
        self.calls = []

    def send_message_batch(self, QueueUrl, Entries):  # noqa: N803 - boto3 names
        self.calls.append([e["Id"] for e in Entries])
        fail = self.failures.pop(0) if self.failures else []
        return {"Successful": [{"Id": e["Id"]} for e in Entries if e["Id"] not in fail],
                "Failed": [{"Id": i, "Code": "InternalError"} for i in fail]}


def test_rejected_entries_are_retried_once():
    client = _PartialFailureClient([["3"]])
    assert SqsQueue("url", client).send_batch([{"n": i} for i in range(5)]) == 5
    assert client.calls == [["0", "1", "2", "3", "4"], ["3"]]


def test_batch_counts_as_unsent_if_entries_keep_failing():
    client = _PartialFailureClient([["3"], ["3"]])
    with pytest.raises(RuntimeError):
        SqsQueue("url", client).send_batch([{"n": i} for i in range(5)])
