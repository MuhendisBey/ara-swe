"""MinIO / S3-compatible immutable artifact store (ADR-011)."""

from __future__ import annotations

import io
from urllib.parse import urlparse

from minio import Minio
from ulid import ULID

from control_plane.artifacts.checksums import compute_sha256, verify_sha256
from control_plane.domain.artifacts import ArtifactRef
from control_plane.domain.errors import ArtifactIntegrityError


class MinioArtifactStore:
    def __init__(
        self,
        *,
        endpoint: str,
        access_key: str,
        secret_key: str,
        bucket: str = "control-plane-artifacts",
        secure: bool = False,
    ) -> None:
        self._client = Minio(
            endpoint=endpoint,
            access_key=access_key,
            secret_key=secret_key,
            secure=secure,
        )
        self._bucket = bucket

    @property
    def bucket(self) -> str:
        return self._bucket

    def ensure_bucket(self) -> None:
        if not self._client.bucket_exists(self._bucket):
            self._client.make_bucket(self._bucket)

    def put_artifact(
        self,
        *,
        task_id: str,
        name: str,
        content: bytes | str,
        summary: str,
        content_type: str = "text/plain; charset=utf-8",
        markings: list[str] | None = None,
    ) -> ArtifactRef:
        self.ensure_bucket()
        raw = content.encode("utf-8") if isinstance(content, str) else content
        digest = compute_sha256(raw)
        artifact_id = str(ULID())
        safe_name = name.lstrip("/").replace("..", "_")
        object_key = f"tasks/{task_id}/{artifact_id}_{safe_name}"

        self._client.put_object(
            bucket_name=self._bucket,
            object_name=object_key,
            data=io.BytesIO(raw),
            length=len(raw),
            content_type=content_type,
        )
        return ArtifactRef(
            artifact_id=artifact_id,
            uri=f"s3://{self._bucket}/{object_key}",
            sha256=digest,
            content_type=content_type,
            size_bytes=len(raw),
            summary=summary[:2048],
            markings=markings or [],
        )

    def get_artifact_bytes(self, ref: ArtifactRef) -> bytes:
        parsed = urlparse(ref.uri)
        if parsed.scheme != "s3":
            raise ArtifactIntegrityError(f"Unsupported artifact URI scheme: {ref.uri!r}")
        bucket = parsed.netloc
        object_key = parsed.path.lstrip("/")
        response = self._client.get_object(bucket, object_key)
        try:
            data = response.read()
        finally:
            response.close()
            response.release_conn()

        if not verify_sha256(data, ref.sha256):
            raise ArtifactIntegrityError(
                f"SHA-256 verification failed for artifact {ref.artifact_id}",
                details={"expected": ref.sha256, "actual": compute_sha256(data)},
            )
        return data
