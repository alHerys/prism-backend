"""The original-file seam: a local folder and an S3 bucket. The bucket is
exercised through botocore's Stubber; no request leaves the machine."""

import io
import uuid

import boto3
import pytest
from botocore.response import StreamingBody
from botocore.stub import Stubber

from app.core.config import Settings
from app.modules.documents.application.ports import StorageUnavailable
from app.modules.documents.infrastructure.original_files import (
    LocalOriginalFiles,
    S3OriginalFiles,
    build_original_files,
    original_key,
    upload_key,
    upload_part_key,
)

DOCUMENT = uuid.UUID("0b8f6c1e-4b8a-4c55-9a3e-2f8b7f2f1a10")
KEY = original_key(DOCUMENT, "pdf")


def test_keys_are_generated_from_the_document_id():
    assert KEY == f"documents/{DOCUMENT}/original.pdf"
    with pytest.raises(ValueError):
        original_key(DOCUMENT, "exe")


def test_stored_uploads_have_keys_for_their_file_and_parts():
    assert upload_key(DOCUMENT, "xlsm") == f"uploads/{DOCUMENT}/original.xlsm"
    assert upload_part_key(DOCUMENT, 200) == f"uploads/{DOCUMENT}/part-200"
    for wrong in (0, 100_000):
        with pytest.raises(ValueError):
            upload_part_key(DOCUMENT, wrong)
    with pytest.raises(ValueError):
        upload_key(DOCUMENT, "csv")


def test_a_local_file_is_kept_across_instances(tmp_path):
    LocalOriginalFiles(tmp_path).put(KEY, b"%PDF-1", "application/pdf")
    assert LocalOriginalFiles(tmp_path).get(KEY, 100) == b"%PDF-1"
    assert (tmp_path / KEY).stat().st_mode & 0o777 == 0o600
    assert not [p for p in tmp_path.rglob("*.part")]


def test_a_local_original_is_never_replaced(tmp_path):
    files = LocalOriginalFiles(tmp_path)
    files.put(KEY, b"%PDF-1", "application/pdf")
    with pytest.raises(StorageUnavailable):
        files.put(KEY, b"%PDF-2", "application/pdf")
    assert files.get(KEY, 100) == b"%PDF-1"
    assert not [p for p in tmp_path.rglob("*.part")]


def test_a_local_file_is_deleted_with_its_folder(tmp_path):
    files = LocalOriginalFiles(tmp_path)
    files.put(KEY, b"%PDF-1", "application/pdf")
    files.delete(KEY)
    assert not (tmp_path / KEY).exists()
    assert not (tmp_path / KEY).parent.exists()
    # Deleting again, or a file never written, is fine.
    files.delete(KEY)


def test_deleting_through_a_symlink_is_refused(tmp_path):
    files = LocalOriginalFiles(tmp_path / "root")
    files.put(KEY, b"%PDF-1", "application/pdf")
    target = tmp_path / "elsewhere.pdf"
    target.write_bytes(b"keep")
    path = tmp_path / "root" / KEY
    path.unlink()
    path.symlink_to(target)
    with pytest.raises(StorageUnavailable):
        files.delete(KEY)
    assert target.read_bytes() == b"keep"


@pytest.mark.parametrize(
    "key", ["../x", "documents/../../etc/passwd", "documents/x/original.pdf", "/abs"]
)
def test_only_generated_keys_are_accepted(tmp_path, key):
    files = LocalOriginalFiles(tmp_path)
    with pytest.raises(ValueError):
        files.put(key, b"x", "application/pdf")
    with pytest.raises(ValueError):
        files.get(key, 10)
    with pytest.raises(ValueError):
        files.delete(key)


def test_a_symlinked_local_file_is_refused(tmp_path):
    files = LocalOriginalFiles(tmp_path / "root")
    files.put(KEY, b"%PDF-1", "application/pdf")
    target = tmp_path / "elsewhere.pdf"
    target.write_bytes(b"secret")
    path = tmp_path / "root" / KEY
    path.unlink()
    path.symlink_to(target)
    with pytest.raises(StorageUnavailable):
        files.get(KEY, 100)


def test_a_missing_local_file_is_unavailable(tmp_path):
    with pytest.raises(StorageUnavailable):
        LocalOriginalFiles(tmp_path).get(KEY, 100)


def s3_client():
    return boto3.client(
        "s3",
        region_name="ap-southeast-1",
        aws_access_key_id="synthetic",
        aws_secret_access_key="synthetic",
    )


def test_a_bucket_stores_and_reads_under_the_prefix():
    client = s3_client()
    files = S3OriginalFiles(client, "prism-files", "/trial/")
    with Stubber(client) as stub:
        stub.add_response(
            "put_object",
            {},
            {
                "Bucket": "prism-files",
                "Key": f"trial/{KEY}",
                "Body": b"%PDF-1",
                "ContentType": "application/pdf",
            },
        )
        stub.add_response(
            "get_object",
            {"Body": StreamingBody(io.BytesIO(b"%PDF-1"), 6)},
            {"Bucket": "prism-files", "Key": f"trial/{KEY}"},
        )
        files.put(KEY, b"%PDF-1", "application/pdf")
        assert files.get(KEY, 100) == b"%PDF-1"
        stub.assert_no_pending_responses()


def test_a_bucket_deletes_under_the_prefix():
    client = s3_client()
    files = S3OriginalFiles(client, "prism-files", "/trial/")
    with Stubber(client) as stub:
        stub.add_response(
            "delete_object", {}, {"Bucket": "prism-files", "Key": f"trial/{KEY}"}
        )
        stub.add_client_error("delete_object", "AccessDenied", http_status_code=403)
        files.delete(KEY)
        with pytest.raises(StorageUnavailable):
            files.delete(KEY)
        stub.assert_no_pending_responses()


def test_bucket_errors_become_storage_unavailable():
    client = s3_client()
    files = S3OriginalFiles(client, "prism-files")
    with Stubber(client) as stub:
        stub.add_client_error("put_object", "AccessDenied", http_status_code=403)
        stub.add_client_error("get_object", "NoSuchKey", http_status_code=404)
        with pytest.raises(StorageUnavailable):
            files.put(KEY, b"%PDF-1", "application/pdf")
        with pytest.raises(StorageUnavailable):
            files.get(KEY, 100)


def test_the_bucket_never_takes_an_unchecked_key():
    files = S3OriginalFiles(s3_client(), "prism-files")
    with pytest.raises(ValueError):
        files.get("../other-bucket-object", 10)
    with pytest.raises(ValueError):
        files.delete("../other-bucket-object")


def test_settings_choose_the_folder_or_the_bucket(tmp_path):
    local = build_original_files(
        Settings(_env_file=None, upload_root=tmp_path)  # pyright: ignore[reportCallIssue]
    )
    assert isinstance(local, LocalOriginalFiles)
    assert local.root == tmp_path / "originals"
    bucket = build_original_files(
        Settings(  # pyright: ignore[reportCallIssue]
            _env_file=None,
            storage_backend="s3",
            s3_bucket="prism-files",
            s3_prefix="trial",
            s3_region="ap-southeast-1",
            s3_endpoint_url="https://bucket.example.test",
        )
    )
    assert isinstance(bucket, S3OriginalFiles)
    assert bucket.bucket == "prism-files"
    assert bucket.prefix == "trial/"
    assert bucket.client.meta.endpoint_url == "https://bucket.example.test"
