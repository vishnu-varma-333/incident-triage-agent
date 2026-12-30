"""Write-once byte storage."""

from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from botocore.exceptions import ClientError

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client


class BlobNotFoundError(KeyError):
    pass


class BlobStore(Protocol):
    def put_if_absent(self, key: str, data: bytes) -> bool:
        """Store data unless the key exists. Returns True if this call wrote it."""
        ...

    def get(self, key: str) -> bytes: ...

    def uri(self, key: str) -> str: ...


class InMemoryBlobStore:
    def __init__(self) -> None:
        self.blobs: dict[str, bytes] = {}

    def put_if_absent(self, key: str, data: bytes) -> bool:
        if key in self.blobs:
            return False
        self.blobs[key] = data
        return True

    def get(self, key: str) -> bytes:
        try:
            return self.blobs[key]
        except KeyError:
            raise BlobNotFoundError(key) from None

    def uri(self, key: str) -> str:
        return f"memory://{key}"


class FilesystemBlobStore:
    """Used for offline replay bundles checked into the repo or restored in CI."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def put_if_absent(self, key: str, data: bytes) -> bool:
        path = self.root / key
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with path.open("xb") as handle:
                handle.write(data)
        except FileExistsError:
            return False
        return True

    def get(self, key: str) -> bytes:
        try:
            return (self.root / key).read_bytes()
        except FileNotFoundError:
            raise BlobNotFoundError(key) from None

    def uri(self, key: str) -> str:
        return (self.root / key).resolve().as_uri()


class S3BlobStore:
    def __init__(self, client: "S3Client", bucket: str) -> None:
        self.client = client
        self.bucket = bucket

    def put_if_absent(self, key: str, data: bytes) -> bool:
        try:
            # Conditional write: the server enforces write-once, with no check-then-put race.
            self.client.put_object(
                Bucket=self.bucket,
                Key=key,
                Body=data,
                ContentType="application/json",
                IfNoneMatch="*",
            )
        except ClientError as error:
            if error.response["Error"]["Code"] == "PreconditionFailed":
                return False
            raise
        return True

    def get(self, key: str) -> bytes:
        try:
            return self.client.get_object(Bucket=self.bucket, Key=key)["Body"].read()
        except ClientError as error:
            if error.response["Error"]["Code"] == "NoSuchKey":
                raise BlobNotFoundError(key) from None
            raise

    def uri(self, key: str) -> str:
        return f"s3://{self.bucket}/{key}"
