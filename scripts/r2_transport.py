"""Shared bounded S3 transport for R2 release readers and publishers.

The SDK owns request retries. Only a successful GET whose response stream is
interrupted may start a fresh GET, and never after an SDK-retried request.
"""
from __future__ import annotations

from functools import partial
import random
import time
from typing import Any, Callable

READ_RETRY_DELAYS = (2, 4, 8)
READ_RETRY_JITTER = 1
READ_CHUNK_BYTES = 1024 * 1024
_OBJECT_OPERATIONS = frozenset({
    "HeadObject", "GetObject", "PutObject", "CopyObject", "ListObjectsV2",
    "DeleteObject", "DeleteObjects", "CreateMultipartUpload", "UploadPart",
    "CompleteMultipartUpload", "AbortMultipartUpload",
})
_THROTTLE_MESSAGES = (
    "reduce your concurrent request rate for the same object",
    "reduce your rate of simultaneous reads on the same object",
)
_PERMANENT_ERROR_CODES = frozenset({
    "accessdenied", "invalidaccesskeyid", "signaturedoesnotmatch", "forbidden",
    "invalidargument", "invalidrequest", "invalidbucketname", "malformedxml",
    "invaliddigest", "baddigest", "entitytoosmall", "entitytoolarge",
    "nosuchkey", "nosuchbucket", "notfound",
})


class R2BodyError(RuntimeError):
    def __init__(self, category: str):
        self.category = category
        super().__init__(f"R2 response body {category}")


def permanent_service_error(response: Any) -> bool:
    """Explicit service rejections take precedence over transient HTTP status."""
    if not isinstance(response, dict) or not isinstance(response.get("Error"), dict):
        return False
    return str(response["Error"].get("Code") or "").strip().lower() in _PERMANENT_ERROR_CODES


def normalize_r2_throttling(response: Any = None, operation: Any = None, **_kwargs: Any) -> None:
    """Let standard/adaptive SDK handlers recognize R2's throttle variants."""
    if getattr(operation, "name", None) not in _OBJECT_OPERATIONS:
        return
    if not isinstance(response, tuple) or len(response) != 2:
        return
    http_response, parsed = response
    if not isinstance(parsed, dict):
        return
    details = parsed.get("Error")
    if details is None:
        details = {}
    if not isinstance(details, dict):
        return
    status = getattr(http_response, "status_code", None)
    code = str(details.get("Code") or "").strip().lower()
    message = str(details.get("Message") or "").lower()
    if not (
        (status == 429 and code in {"", "429", "serviceunavailable"})
        or (status == 503 and code == "serviceunavailable"
            and any(text in message for text in _THROTTLE_MESSAGES))
    ):
        return
    # Named permission and validation errors are intentionally unchanged.
    details["Code"] = "SlowDown"
    parsed["Error"] = details


def reject_r2_permanent_error(response: Any = None, operation: Any = None,
                             attempts: int = 1, exception_factory: Any = None,
                             **_kwargs: Any) -> None:
    """Preserve explicit rejections even when R2 sends a transient status.

    Botocore 1.44 also classifies unmodeled errors by HTTP 429.  S3 does not
    model AccessDenied on every object operation, so leaving its code intact
    no longer prevents retries or adaptive throttling.  Raise before those
    handlers without changing the service's error code, status or message.
    Returning False is not a compatible veto on older botocore endpoints.
    """
    if getattr(operation, "name", None) not in _OBJECT_OPERATIONS:
        return
    if not isinstance(response, tuple) or len(response) != 2:
        return
    http_response, parsed = response
    if getattr(http_response, "status_code", None) not in {429, 500, 502, 503, 504}:
        return
    if not permanent_service_error(parsed):
        return
    from botocore.exceptions import ClientError

    parsed.setdefault("ResponseMetadata", {})["RetryAttempts"] = attempts - 1
    error_class = exception_factory(parsed["Error"]["Code"]) if exception_factory else ClientError
    raise error_class(parsed, operation.name)


def install_r2_retry_handler(client: Any) -> Any:
    client.meta.events.register_first("needs-retry.s3", normalize_r2_throttling,
                                      unique_id="r2-object-throttling")
    client.meta.events.register_first(
        "needs-retry.s3",
        partial(reject_r2_permanent_error, exception_factory=client.exceptions.from_code),
        unique_id="r2-object-permanent-errors",
    )
    client._r2_native_retry_policy = True
    return client


def native_retry_handler_installed(client: Any) -> bool:
    return getattr(client, "_r2_native_retry_policy", False) is True


def sdk_retry_count(response: Any) -> int | None:
    """None means absent, -1 means unreadable; neither proves a zero budget."""
    if not isinstance(response, dict):
        return None
    metadata = response.get("ResponseMetadata") or {}
    if not isinstance(metadata, dict):
        return -1
    if "RetryAttempts" not in metadata:
        return None
    value = metadata["RetryAttempts"]
    return value if type(value) is int and value >= 0 else -1


def request_retry_count(error: BaseException) -> int | None:
    """Find SDK authority even inside boto3's S3UploadFailedError wrapper."""
    pending, seen = [error], set()
    counts = []
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        count = sdk_retry_count(getattr(current, "response", None))
        if count is not None:
            counts.append(count)
        pending.extend(item for item in (current.__cause__, current.__context__)
                       if isinstance(item, BaseException))
    if -1 in counts:
        return -1
    return max(counts) if counts else None


def retryable_stream_error(error: BaseException) -> bool:
    transport_errors: tuple[type[BaseException], ...] = (TimeoutError, ConnectionError)
    try:
        from botocore.exceptions import (
            ConnectionClosedError, ConnectTimeoutError, EndpointConnectionError,
            IncompleteReadError, ReadTimeoutError, ResponseStreamingError,
        )
    except ImportError:
        pass
    else:
        transport_errors += (ConnectionClosedError, ConnectTimeoutError, EndpointConnectionError,
                             IncompleteReadError, ReadTimeoutError, ResponseStreamingError)
    return isinstance(error, transport_errors)


def transient_request_error(error: BaseException) -> bool:
    """Identify a readback-worthy write outcome, including transfer wrappers."""
    pending, seen = [error], set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        response = getattr(current, "response", None)
        if isinstance(response, dict):
            details, metadata = response.get("Error") or {}, response.get("ResponseMetadata") or {}
            code = str(details.get("Code") or "").lower() if isinstance(details, dict) else ""
            status = str(metadata.get("HTTPStatusCode") or "") if isinstance(metadata, dict) else ""
            if permanent_service_error(response) or code == "404" or status in {"401", "403", "404"}:
                return False
            if code in {"408", "429", "500", "502", "503", "504", "slowdown", "throttling",
                        "requestlimitexceeded", "serviceunavailable", "internalerror", "requesttimeout"} or status in {
                        "408", "429", "500", "502", "503", "504"}:
                return True
        if retryable_stream_error(current):
            return True
        pending.extend(item for item in (current.__cause__, current.__context__)
                       if isinstance(item, BaseException))
    return False


def read_r2_into(client: Any, bucket: str, key: str, *, maximum: int,
                 reset: Callable[[], None], write: Callable[[bytes], Any],
                 validate_response: Callable[[dict[str, Any]], None] | None = None,
                 require_content_length: bool = False, **get_kwargs: Any) -> int:
    """Consume bounded chunks, resetting the sink before each body attempt.

    Only failures raised by reading the response body may restart a GET. Local
    sink failures and an SDK-retried request never receive another retry chain.
    """
    if type(maximum) is not int or maximum <= 0:
        raise ValueError("R2 response bound must be a positive integer")
    for attempt in range(len(READ_RETRY_DELAYS) + 1):
        response = None
        stream_failed = False
        try:
            response = client.get_object(Bucket=bucket, Key=key, **get_kwargs)
            stream = response["Body"]
            try:
                if validate_response is not None:
                    validate_response(response)
                declared = response.get("ContentLength")
                if (declared is None and require_content_length) or (
                    declared is not None and (type(declared) is not int or declared < 0
                                              or declared > maximum
                                              or (require_content_length and declared == 0))
                ):
                    raise R2BodyError("size_invalid")
                reset()
                size = 0
                while True:
                    try:
                        chunk = stream.read(min(READ_CHUNK_BYTES, maximum - size + 1))
                    except Exception:
                        stream_failed = True
                        raise
                    if not isinstance(chunk, bytes):
                        raise R2BodyError("size_invalid")
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > maximum:
                        raise R2BodyError("size_invalid")
                    write(chunk)
                if declared is not None and size != declared:
                    raise R2BodyError("size_mismatch")
                return size
            finally:
                close = getattr(stream, "close", None)
                if close is not None:
                    close()
        except Exception as error:
            if (attempt == len(READ_RETRY_DELAYS) or not stream_failed
                or not retryable_stream_error(error)
                or request_retry_count(error) not in {None, 0}
                or sdk_retry_count(response) not in {None, 0}):
                raise
            time.sleep(READ_RETRY_DELAYS[attempt] + random.uniform(0, READ_RETRY_JITTER))
    raise AssertionError("Unreachable R2 read retry state")


def read_r2_bytes(client: Any, bucket: str, key: str, *, maximum: int,
                  validate_response: Callable[[dict[str, Any]], None] | None = None,
                  require_content_length: bool = False, **get_kwargs: Any) -> bytes:
    chunks: list[bytes] = []
    read_r2_into(client, bucket, key, maximum=maximum, reset=chunks.clear, write=chunks.append,
                 validate_response=validate_response,
                 require_content_length=require_content_length, **get_kwargs)
    return b"".join(chunks)
