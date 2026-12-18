"""Tests unitaires de l'API : AWS est simulé par moto, Floci n'est pas nécessaire."""

import io
import json
import os
import sys

import boto3
import pytest
from moto import mock_aws
from prometheus_client import REGISTRY
from prometheus_client.parser import text_string_to_metric_families

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

os.environ.pop("AWS_ENDPOINT_URL", None)  # moto intercepte les appels boto3 « réels »
os.environ.update(AWS_ACCESS_KEY_ID="test", AWS_SECRET_ACCESS_KEY="test", AWS_DEFAULT_REGION="us-east-1")

import app as api  # noqa: E402


@pytest.fixture
def client():
    with mock_aws():
        boto3.client("s3").create_bucket(Bucket="uploads")
        boto3.client("sqs").create_queue(QueueName="jobs")
        boto3.client("dynamodb").create_table(
            TableName="results",
            KeySchema=[{"AttributeName": "job_id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "job_id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        yield api.app.test_client()


def upload(client, content=b"hello world\n", name="hello.txt"):
    return client.post("/upload", data={"file": (io.BytesIO(content), name)},
                       content_type="multipart/form-data")


def test_healthz_ok(client):
    resp = client.get("/healthz")
    assert resp.status_code == 200
    assert resp.get_json()["status"] == "ok"
    assert resp.get_json()["version"] == api.APP_VERSION


def test_healthz_unavailable_when_bucket_is_missing(client):
    boto3.client("s3").delete_bucket(Bucket="uploads")

    resp = client.get("/healthz")

    assert resp.status_code == 503
    assert resp.get_json() == {"status": "error"}


def test_upload_returns_202_and_job_id(client):
    resp = upload(client)
    assert resp.status_code == 202
    assert len(resp.get_json()["job_id"]) == 36


def test_upload_without_file_is_400(client):
    assert client.post("/upload").status_code == 400


def test_upload_deposits_file_in_s3(client, monkeypatch):
    monkeypatch.setattr(api.uuid, "uuid4", lambda: "job-test")

    upload(client, content=b"upload payload")

    body = boto3.client("s3").get_object(
        Bucket="uploads", Key="job-test/hello.txt"
    )["Body"].read()
    assert body == b"upload payload"


def test_upload_writes_s3_dynamodb_and_sqs(client):
    job_id = upload(client).get_json()["job_id"]
    # S3 : le fichier est rangé sous <job_id>/<filename>
    body = boto3.client("s3").get_object(Bucket="uploads", Key=f"{job_id}/hello.txt")["Body"].read()
    assert body == b"hello world\n"
    # DynamoDB : le job est marqué PENDING avant d'être publié dans SQS.
    item = boto3.resource("dynamodb").Table("results").get_item(
        Key={"job_id": job_id}
    )["Item"]
    assert item["status"] == "PENDING"
    assert item["filename"] == "hello.txt"
    assert item["submitted_at"]
    # SQS : le message respecte le contrat
    sqs = boto3.client("sqs")
    url = sqs.get_queue_url(QueueName="jobs")["QueueUrl"]
    msg = json.loads(sqs.receive_message(QueueUrl=url)["Messages"][0]["Body"])
    assert msg["job_id"] == job_id
    assert msg["bucket"] == "uploads"
    assert msg["key"] == f"{job_id}/hello.txt"
    assert msg["submitted_at"] == item["submitted_at"]


def test_status_pending_then_404(client):
    job_id = upload(client).get_json()["job_id"]
    resp = client.get(f"/status/{job_id}")
    assert resp.status_code == 200
    assert resp.get_json()["status"] == "PENDING"
    assert client.get("/status/inconnu").status_code == 404


def test_metrics_exposes_counters(client):
    payload = b"metrics payload"
    before_uploads = REGISTRY.get_sample_value("uploads_total") or 0
    before_bytes = REGISTRY.get_sample_value("upload_bytes_sum") or 0
    before_requests = REGISTRY.get_sample_value(
        "http_requests_total", {"route": "/upload", "code": "202"}
    ) or 0
    before_small_bucket = REGISTRY.get_sample_value(
        "upload_bytes_bucket", {"le": "100.0"}
    ) or 0

    upload(client, content=payload)

    text = client.get("/metrics").get_data(as_text=True)
    assert REGISTRY.get_sample_value("uploads_total") == before_uploads + 1
    assert REGISTRY.get_sample_value("upload_bytes_sum") == before_bytes + len(payload)
    assert REGISTRY.get_sample_value(
        "http_requests_total", {"route": "/upload", "code": "202"}
    ) == before_requests + 1
    assert REGISTRY.get_sample_value(
        "upload_bytes_bucket", {"le": "100.0"}
    ) == before_small_bucket + 1
    assert "uploads_total" in text
    assert "http_requests_total" in text
    assert "upload_bytes_bucket" in text
    assert 'route="/upload"' in text
    assert 'code="202"' in text
    assert "upload_bytes_sum" in text
    upload_bytes = next(
        family for family in text_string_to_metric_families(text)
        if family.name == "upload_bytes"
    )
    finite_buckets = [
        float(sample.labels["le"])
        for sample in upload_bytes.samples
        if sample.name == "upload_bytes_bucket" and sample.labels["le"] != "+Inf"
    ]
    assert max(finite_buckets) == 10_000_000


def test_read_secret_prefers_file(tmp_path, monkeypatch):
    (tmp_path / "aws_access_key_id").write_text("from-file\n")
    monkeypatch.setattr(api, "SECRETS_DIR", str(tmp_path))
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "from-env")
    assert api.read_secret("aws_access_key_id", "AWS_ACCESS_KEY_ID") == "from-file"
    assert api.read_secret("absent", "AWS_ACCESS_KEY_ID") == "from-env"
