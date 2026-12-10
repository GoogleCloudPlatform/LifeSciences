# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Shared thread-safe in-memory GCP test doubles (GCS and Cloud Batch)."""

from __future__ import annotations

import io
import threading
import types
from typing import Any

from batch_runner.gcs_cache import parse_gcs_uri

_REAL_OPEN = open


class FakePreconditionFailed(Exception):
    """Minimal HTTP 412 error compatible with ``gcs_cache.upload_file_atomic``."""

    code = 412


class FakeRangeNotSatisfiable(Exception):
    """Minimal HTTP 416 error compatible with ``ProgressStreamReader``."""

    code = 416


class FakeNotFound(FileNotFoundError):
    """Minimal HTTP 404 error compatible with both FileNotFoundError and GCS NotFound checks."""

    code = 404


class InMemoryBlob:
    """In-memory GCS Blob supporting atomic ``if_generation_match=0`` uploads, generations, and streaming reads."""

    def __init__(
        self,
        store: dict[tuple[str, str], bytes],
        lock: threading.Lock,
        bucket: str,
        name: str,
        *,
        generations: dict[tuple[str, str], int] | None = None,
        gen_counter: list[int] | None = None,
        upload_log: list[dict[str, Any]] | None = None,
        pinned_generation: int | None = None,
    ) -> None:
        self._store = store
        self._lock = lock
        self._bucket = bucket
        self.name = name
        self._generations = generations if generations is not None else {}
        self._gen_counter = gen_counter if gen_counter is not None else [0]
        self._upload_log = upload_log
        self._pinned_generation = pinned_generation

    @property
    def generation(self) -> int | None:
        if self._pinned_generation is not None:
            return self._pinned_generation
        with self._lock:
            return self._generations.get((self._bucket, self.name))

    @property
    def size(self) -> int | None:
        with self._lock:
            data = self._store.get((self._bucket, self.name))
            return len(data) if data is not None else None

    def exists(self) -> bool:
        with self._lock:
            return (self._bucket, self.name) in self._store

    def reload(self) -> None:
        with self._lock:
            if (self._bucket, self.name) not in self._store:
                raise FakeNotFound(f"GCS object not found: gs://{self._bucket}/{self.name}")

    def delete(self, *, if_generation_match: int | None = None) -> None:
        key = (self._bucket, self.name)
        with self._lock:
            if key not in self._store:
                raise FakeNotFound(f"GCS object not found: gs://{self._bucket}/{self.name}")
            if (
                if_generation_match is not None
                and self._generations.get(key) != if_generation_match
            ):
                raise FakePreconditionFailed(
                    f"412 generation mismatch for gs://{self._bucket}/{self.name}: "
                    f"expected {if_generation_match}, got {self._generations.get(key)}"
                )
            del self._store[key]
            self._generations.pop(key, None)

    def upload_from_filename(
        self,
        local_path: str,
        content_type: str | None = None,
        if_generation_match: int | None = None,
    ) -> None:
        with _REAL_OPEN(local_path, "rb") as f:
            payload = f.read()
        self._put(payload, content_type=content_type, if_generation_match=if_generation_match)

    def upload_from_string(
        self,
        data: str | bytes,
        content_type: str | None = None,
        if_generation_match: int | None = None,
    ) -> None:
        payload = data.encode("utf-8") if isinstance(data, str) else bytes(data)
        self._put(payload, content_type=content_type, if_generation_match=if_generation_match)

    def _put(
        self,
        payload: bytes,
        *,
        content_type: str | None,
        if_generation_match: int | None,
    ) -> None:
        key = (self._bucket, self.name)
        with self._lock:
            if self._upload_log is not None:
                self._upload_log.append(
                    {
                        "bucket": self._bucket,
                        "name": self.name,
                        "content_type": content_type,
                        "if_generation_match": if_generation_match,
                    }
                )
            if if_generation_match == 0 and key in self._store:
                raise FakePreconditionFailed(
                    f"412 object already exists: gs://{self._bucket}/{self.name}"
                )
            self._store[key] = payload
            self._gen_counter[0] += 1
            self._generations[key] = self._gen_counter[0]

    def download_to_filename(self, local_path: str) -> None:
        payload = self.download_as_bytes()
        with _REAL_OPEN(local_path, "wb") as f:
            f.write(payload)

    def download_as_bytes(
        self,
        start: int | None = None,
        end: int | None = None,
        if_generation_match: int | None = None,
    ) -> bytes:
        key = (self._bucket, self.name)
        with self._lock:
            if key not in self._store:
                raise FakeNotFound(f"GCS object not found: gs://{self._bucket}/{self.name}")
            if (
                if_generation_match is not None
                and self._generations.get(key) != if_generation_match
            ):
                raise FakePreconditionFailed(
                    f"412 generation mismatch for gs://{self._bucket}/{self.name}: "
                    f"expected {if_generation_match}, got {self._generations.get(key)}"
                )
            data = self._store[key]
            if start is None and end is None:
                return data
            s = start or 0
            if s < 0 or s >= len(data):
                raise FakeRangeNotSatisfiable(
                    f"416 Requested range start={s} out of bounds for length={len(data)}"
                )
            if end is not None:
                return data[s : end + 1]
            return data[s:]

    def open(
        self,
        mode: str = "rb",
        *,
        if_generation_match: int | None = None,
    ) -> io.BytesIO | io.StringIO:
        raw = self.download_as_bytes(if_generation_match=if_generation_match)
        if "b" in mode:
            return io.BytesIO(raw)
        return io.StringIO(raw.decode("utf-8"))


class InMemoryBucket:
    """In-memory GCS Bucket."""

    def __init__(
        self,
        store: dict[tuple[str, str], bytes],
        lock: threading.Lock,
        name: str,
        *,
        generations: dict[tuple[str, str], int] | None = None,
        gen_counter: list[int] | None = None,
        upload_log: list[dict[str, Any]] | None = None,
        copy_log: list[tuple[str, str]] | None = None,
    ) -> None:
        self._store = store
        self._lock = lock
        self.name = name
        self._generations = generations if generations is not None else {}
        self._gen_counter = gen_counter if gen_counter is not None else [0]
        self._upload_log = upload_log
        self._copy_log = copy_log

    def blob(self, name: str) -> InMemoryBlob:
        return InMemoryBlob(
            self._store,
            self._lock,
            self.name,
            name,
            generations=self._generations,
            gen_counter=self._gen_counter,
            upload_log=self._upload_log,
        )

    def get_blob(self, name: str) -> InMemoryBlob | None:
        with self._lock:
            if (self.name, name) not in self._store:
                return None
            snap_gen = self._generations.get((self.name, name))
        return InMemoryBlob(
            self._store,
            self._lock,
            self.name,
            name,
            generations=self._generations,
            gen_counter=self._gen_counter,
            upload_log=self._upload_log,
            pinned_generation=snap_gen,
        )

    def copy_blob(
        self,
        src_blob: InMemoryBlob,
        dst_bucket: InMemoryBucket,
        dst_name: str,
        *,
        if_generation_match: int | None = None,
        if_source_generation_match: int | None = None,
    ) -> None:
        src_key = (src_blob._bucket, src_blob.name)
        with self._lock:
            if src_key not in self._store:
                raise FileNotFoundError(
                    f"GCS object not found: gs://{src_blob._bucket}/{src_blob.name}"
                )
            if (
                if_source_generation_match is not None
                and self._generations.get(src_key) != if_source_generation_match
            ):
                raise FakePreconditionFailed(
                    f"412 source generation mismatch for gs://{src_blob._bucket}/{src_blob.name}: "
                    f"expected {if_source_generation_match}, got {self._generations.get(src_key)}"
                )
            dst_key = (dst_bucket.name, dst_name)
            if if_generation_match == 0 and dst_key in self._store:
                raise FakePreconditionFailed(
                    f"412 object already exists: gs://{dst_bucket.name}/{dst_name}"
                )
            self._store[dst_key] = self._store[src_key]
            self._gen_counter[0] += 1
            self._generations[dst_key] = self._gen_counter[0]
            if self._copy_log is not None:
                self._copy_log.append(
                    (
                        f"gs://{src_blob._bucket}/{src_blob.name}",
                        f"gs://{dst_bucket.name}/{dst_name}",
                    )
                )

    def list_blobs(self, prefix: str = "", *, max_results: int | None = None) -> list[InMemoryBlob]:
        with self._lock:
            items = sorted(
                (blob_name, self._generations.get((bkt, blob_name)))
                for (bkt, blob_name) in self._store
                if bkt == self.name and blob_name.startswith(prefix)
            )
        if max_results is not None:
            items = items[:max_results]
        return [
            InMemoryBlob(
                self._store,
                self._lock,
                self.name,
                n,
                generations=self._generations,
                gen_counter=self._gen_counter,
                upload_log=self._upload_log,
                pinned_generation=gen,
            )
            for n, gen in items
        ]


class InMemoryGCSClient:
    """Thread-safe in-memory GCS client for unit tests."""

    def __init__(self, project: str | None = None) -> None:
        self.project = project
        self._store: dict[tuple[str, str], bytes] = {}
        self._generations: dict[tuple[str, str], int] = {}
        self._gen_counter: list[int] = [0]
        self._lock = threading.Lock()
        self.upload_log: list[dict[str, Any]] = []
        self.copy_log: list[tuple[str, str]] = []

    def bucket(self, name: str) -> InMemoryBucket:
        return InMemoryBucket(
            self._store,
            self._lock,
            name,
            generations=self._generations,
            gen_counter=self._gen_counter,
            upload_log=self.upload_log,
            copy_log=self.copy_log,
        )

    def put_bytes(self, uri: str, data: bytes) -> None:
        bkt, blob_name = parse_gcs_uri(uri)
        with self._lock:
            self._store[(bkt, blob_name)] = bytes(data)
            self._gen_counter[0] += 1
            self._generations[(bkt, blob_name)] = self._gen_counter[0]

    def put_text(self, uri: str, text: str) -> None:
        self.put_bytes(uri, text.encode("utf-8"))

    def get_bytes(self, uri: str) -> bytes:
        bkt, blob_name = parse_gcs_uri(uri)
        with self._lock:
            return self._store[(bkt, blob_name)]

    def get_text(self, uri: str) -> str:
        return self.get_bytes(uri).decode("utf-8")

    def exists(self, uri: str) -> bool:
        bkt, blob_name = parse_gcs_uri(uri)
        with self._lock:
            return (bkt, blob_name) in self._store

    def names_under(self, prefix: str, bucket: str) -> set[str]:
        with self._lock:
            return {
                blob_name[len(prefix) :].lstrip("/")
                for (bkt, blob_name) in self._store
                if bkt == bucket and blob_name.startswith(prefix)
            }


def make_batch_job_state(
    state: str,
    *,
    name: str = "projects/p/locations/r/jobs/j1",
    uid: str = "uid-1234",
    events: list[str] | None = None,
    machine_type: str = "",
) -> types.SimpleNamespace:
    """Build a lightweight Cloud Batch Job object matching ``extract_job_state_name``."""
    task_groups = {}
    if machine_type:
        task_groups["group0"] = types.SimpleNamespace(
            instances=[types.SimpleNamespace(machine_type=machine_type)]
        )
    return types.SimpleNamespace(
        name=name,
        uid=uid,
        status=types.SimpleNamespace(
            state=types.SimpleNamespace(name=state),
            status_events=[
                types.SimpleNamespace(
                    event_time=f"2026-12-11T00:00:{i:02d}Z",
                    type_="STATUS_CHANGED",
                    description=e,
                )
                for i, e in enumerate(events or [])
            ],
            task_groups=task_groups,
        ),
    )


class FakeBatchClient:
    """In-memory ``BatchServiceClient`` with configurable poll sequence and hooks."""

    def __init__(
        self,
        poll_responses: list[Any] | None = None,
        *,
        on_create: Any | None = None,
        uid: str = "uid-1234",
    ) -> None:
        self._poll_responses = list(poll_responses or [make_batch_job_state("SUCCEEDED", uid=uid)])
        self._on_create = on_create
        self._uid = uid
        self.created_requests: list[Any] = []
        self.get_calls: list[str] = []
        self.cancelled_names: list[str] = []

    def create_job(self, request: Any) -> types.SimpleNamespace:
        self.created_requests.append(request)
        job_name = f"{request.parent}/jobs/{request.job_id}"
        if callable(self._on_create):
            self._on_create(request, job_name)
        return types.SimpleNamespace(name=job_name, uid=self._uid)

    def get_job(self, request: Any) -> Any:
        self.get_calls.append(request.name)
        idx = min(len(self.get_calls) - 1, len(self._poll_responses) - 1)
        item = self._poll_responses[idx]
        if isinstance(item, BaseException):
            raise item
        if isinstance(item, str):
            return make_batch_job_state(item, name=request.name, uid=self._uid)
        return item

    def cancel_job(self, request: Any) -> None:
        self.cancelled_names.append(request.name)


def make_artifact(
    path: str, uri: str, metadata: dict[str, Any] | None = None
) -> types.SimpleNamespace:
    """Create a minimal KFP Artifact stub."""
    return types.SimpleNamespace(path=path, uri=uri, metadata=dict(metadata or {}))
