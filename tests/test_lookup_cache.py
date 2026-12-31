from __future__ import annotations

import multiprocessing
import os
import platform
import queue
import random
import socket
import threading
import time

from collections.abc import Callable, Generator
from contextlib import contextmanager, nullcontext
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
from multiprocessing.managers import SyncManager
from multiprocessing.process import BaseProcess
from multiprocessing.queues import Queue as mp_Queue
from pathlib import Path
from typing import Any, Literal
from unittest.mock import MagicMock, patch

import pytest
import requests

from typing_extensions import override
from urllib3.util.retry import Retry

from conda_lock.lookup import DEFAULT_MAPPING_URL
from conda_lock.lookup_cache import (
    REQUEST_TIMEOUT_SECONDS,
    cached_download_file,
    clear_old_files_from_cache,
    uncached_download_file,
)
from conda_lock.lookup_cache import (
    logger as lookup_cache_logger,
)


def determine_number_of_workers_in_concurrent_test(
    concurrency_method: Literal["multiprocessing", "multithreading"],
) -> int:
    if concurrency_method == "multithreading":
        return 30
    elif concurrency_method == "multiprocessing":
        start_method = (
            multiprocessing.get_start_method(allow_none=True)
            or multiprocessing.get_all_start_methods()[0]
        )
        if start_method == "fork":
            return 30
        elif platform.system() == "Windows":
            return 3
        else:
            # spawn (macOS) and forkserver (Linux on Python 3.14+)
            return 5
    else:
        raise ValueError(f"Invalid concurrency method: {concurrency_method}")


@contextmanager
def _concurrent_download_patches(
    url: str,
    num_workers: int,
    worker_names_emitting_lock_warnings: mp_Queue[str] | queue.Queue[str],
    worker_names_calling_requests_get: mp_Queue[str] | queue.Queue[str],
    request_count: Any,
    state_lock: Any,
    all_workers_accounted_for: Any,
    accounted_workers: Any,
    current_worker_func: Callable[[], BaseProcess] | Callable[[], threading.Thread],
) -> Generator[None]:
    original_session_get = requests.Session.get

    def _mark_worker_accounted_for(worker_name: str) -> None:
        with state_lock:
            accounted_workers[worker_name] = True
            if len(accounted_workers) >= num_workers:
                all_workers_accounted_for.set()

    def mock_get(self: requests.Session, *args: Any, **kwargs: Any) -> Any:
        request_url = args[0] if args else kwargs.get("url")
        # Only mock the expected URL used by this worker; delegate all other URLs
        if request_url == url:
            worker_name = current_worker_func().name
            worker_names_calling_requests_get.put(worker_name)
            with state_lock:
                request_count.value += 1
                accounted_workers[worker_name] = True
                if len(accounted_workers) >= num_workers:
                    all_workers_accounted_for.set()
            # Hold the FileLock until every other worker has timed out once and
            # logged a lock warning (with a finite fallback so regressions cannot
            # hang the test suite).
            all_workers_accounted_for.wait(timeout=15)
            response = MagicMock()
            response.content = b"content"
            response.status_code = 200
            return response
        else:
            return original_session_get(self, *args, **kwargs)

    def mock_warning(msg: str, *args: Any, **kwargs: Any) -> None:
        if "Failed to acquire lock" in msg:
            worker_name = current_worker_func().name
            worker_names_emitting_lock_warnings.put(worker_name)
            _mark_worker_accounted_for(worker_name)
            # Wait until every worker is accounted for before retrying FileLock
            # so early waiters cannot time out a second time while mock_get is
            # still waiting on a delayed straggler worker.
            all_workers_accounted_for.wait(timeout=15)

    with (
        patch.object(requests.Session, "get", autospec=True, side_effect=mock_get),
        patch("conda_lock.lookup_cache.logger.warning", side_effect=mock_warning),
    ):
        yield


def _concurrent_download_worker(
    url,
    num_workers,
    cache_root,
    result_queue,
    worker_names_emitting_lock_warnings,
    worker_names_calling_requests_get,
    request_count,
    state_lock,
    start_barrier,
    all_workers_accounted_for,
    accounted_workers,
    current_worker_func,
    patch_in_worker,
):
    """Download the file in a worker and store the result in a queue."""
    patch_context = (
        _concurrent_download_patches(
            url,
            num_workers,
            worker_names_emitting_lock_warnings,
            worker_names_calling_requests_get,
            request_count,
            state_lock,
            all_workers_accounted_for,
            accounted_workers,
            current_worker_func,
        )
        if patch_in_worker
        else nullcontext()
    )
    with patch_context:
        # Wait until all workers have finished starting up and importing modules
        # before starting the FileLock timeout clock.
        start_barrier.wait(timeout=60)
        # Randomize which worker calls cached_download_file first
        time.sleep(random.uniform(0, 0.05))
        result = cached_download_file(
            url, cache_subdir_name="test_cache", cache_root=cache_root
        )
        result_queue.put(result)


@pytest.fixture
def mock_cache_dir(tmp_path):
    cache_dir = tmp_path / "cache" / "test_cache"
    cache_dir.mkdir(parents=True)
    return cache_dir


@pytest.mark.parametrize("use_caching_function", [True, False])
def test_download_file_uncached(tmp_path, use_caching_function):
    with patch("requests.Session.get") as mock_get:
        mock_response = MagicMock()
        mock_response.content = b"test content"
        mock_get.return_value = mock_response

        if use_caching_function:
            result = cached_download_file(
                "https://example.com/test",
                cache_subdir_name="test_cache",
                cache_root=tmp_path,
            )
        else:
            result = uncached_download_file("https://example.com/test")

        assert result == b"test content"
        mock_get.assert_called_once_with(
            "https://example.com/test",
            headers={"User-Agent": "conda-lock"},
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
        mock_response.raise_for_status.assert_called_once()


def test_clear_old_files_from_cache(mock_cache_dir):
    """Verify that files older than the max age are removed."""
    old_file = mock_cache_dir / "old_file.txt"
    recent_file = mock_cache_dir / "recent_file.txt"
    future_file = mock_cache_dir / "future_file.txt"

    old_file.touch()
    recent_file.touch()
    future_file.touch()

    # Set the modification and access times of each file
    t = time.time()
    os.utime(old_file, (t - 100, t - 100))
    os.utime(recent_file, (t - 20, t - 20))
    os.utime(future_file, (t + 100, t + 100))

    clear_old_files_from_cache(mock_cache_dir, max_age_seconds=22)

    # Only the recent file is in the correct time range
    assert not old_file.exists()
    assert recent_file.exists()
    assert not future_file.exists()

    # Immediately rerunning it again should not change anything
    clear_old_files_from_cache(mock_cache_dir, max_age_seconds=25)
    assert recent_file.exists()

    # Lowering the max age should remove the file
    clear_old_files_from_cache(mock_cache_dir, max_age_seconds=15)
    assert not recent_file.exists()


def test_clear_old_files_from_cache_invalid_directory(tmp_path):
    """Verify that only paths within a 'cache' directory are accepted.

    This is a safety measure to prevent accidental deletion of files
    outside of a cache directory.
    """
    valid_cache_dir = tmp_path / "cache" / "valid"
    invalid_cache_dir = tmp_path / "not-cache" / "invalid"

    valid_cache_dir.mkdir(parents=True)
    invalid_cache_dir.mkdir(parents=True)
    clear_old_files_from_cache(valid_cache_dir, max_age_seconds=10)
    with pytest.raises(ValueError):
        clear_old_files_from_cache(Path(invalid_cache_dir), max_age_seconds=10)


def test_cached_download_file(tmp_path):
    """Simulate an interaction with a remote server to test the cache.

    * Download the file for the first time
    * Retrieve the file again immediately (should be cached without sending a request)
    * Retrieve the file again twice more but check that the remote file has been updated
      (should get 304 Not Modified and return the cached version)
    * Retrieve the file again but check that the remote file has been updated
      (should get 200 OK and return the updated version)
    * Retrieve the file again immediately (should be cached without sending a request)
    """
    url = "https://example.com/test.json"
    with patch("requests.Session.get") as mock_get:
        mock_response = MagicMock()
        mock_response.content = b"previous content"
        mock_response.status_code = 200
        mock_response.headers = {"ETag": "previous-etag"}
        mock_get.return_value = mock_response

        # Warm the cache
        result = cached_download_file(
            url, cache_subdir_name="test_cache", cache_root=tmp_path
        )
        assert result == b"previous content"
        assert mock_get.call_count == 1
        # No ETag should have been sent because we downloaded for the first time
        assert mock_get.call_args[1]["headers"].get("If-None-Match") is None

        # Calling again immediately should directly return the cached result
        # without sending a new request
        result = cached_download_file(
            url, cache_subdir_name="test_cache", cache_root=tmp_path
        )
        assert result == b"previous content"
        assert mock_get.call_count == 1

    # Now we test HTTP 304 Not Modified
    # We trigger a request by setting dont_check_if_newer_than_seconds to 0
    with patch("requests.Session.get") as mock_get:
        mock_response = MagicMock()
        mock_response.content = b"Should be ignored"
        mock_response.status_code = 304
        mock_response.headers = {"ETag": "Should be ignored"}
        mock_get.return_value = mock_response

        for call_count in range(1, 2 + 1):
            # This time we should send the ETag and get a 304
            result = cached_download_file(
                url,
                cache_subdir_name="test_cache",
                cache_root=tmp_path,
                dont_check_if_newer_than_seconds=0,
            )
            assert result == b"previous content"
            assert mock_get.call_count == call_count
            assert (
                mock_get.call_args[1]["headers"].get("If-None-Match") == "previous-etag"
            )

    # Now we test HTTP 200 OK with a new ETag to simulate the remote file being updated
    with patch("requests.Session.get") as mock_get:
        mock_response = MagicMock()
        mock_response.content = b"new content"
        mock_response.status_code = 200
        mock_response.headers = {"ETag": "new-etag"}
        mock_get.return_value = mock_response

        result = cached_download_file(
            url,
            cache_subdir_name="test_cache",
            cache_root=tmp_path,
            dont_check_if_newer_than_seconds=0,
        )
        assert result == b"new content"
        assert mock_get.call_count == 1
        assert mock_get.call_args[1]["headers"].get("If-None-Match") == "previous-etag"

    # Verify that we picked up the new content and sent the new ETag
    with patch("requests.Session.get") as mock_get:
        mock_response = MagicMock()
        mock_response.content = b"Should be ignored"
        mock_response.status_code = 304
        mock_response.headers = {"ETag": "Should be ignored"}
        mock_get.return_value = mock_response

        result = cached_download_file(
            url,
            cache_subdir_name="test_cache",
            cache_root=tmp_path,
            dont_check_if_newer_than_seconds=0,
        )
        assert result == b"new content"
        assert mock_get.call_count == 1
        assert mock_get.call_args[1]["headers"].get("If-None-Match") == "new-etag"

        # Verify that we return the updated content without sending a new request
        result = cached_download_file(
            url,
            cache_subdir_name="test_cache",
            cache_root=tmp_path,
        )
        assert result == b"new content"
        assert mock_get.call_count == 1


def test_download_mapping_file(tmp_path):
    """Verify that we can download the actual mapping file and that it is cached."""
    url = DEFAULT_MAPPING_URL
    original_session_get = requests.Session.get

    responses: list[requests.Response] = []

    def wrapped_get(self, *args, **kwargs):
        """Wrap Session.get to capture the response."""
        response = original_session_get(self, *args, **kwargs)
        responses.append(response)
        return response

    # Initial download and cache
    with patch.object(
        requests.Session, "get", autospec=True, side_effect=wrapped_get
    ) as mock_get:
        result = cached_download_file(
            url, cache_subdir_name="test_cache", cache_root=tmp_path
        )
        # Ensure the response is valid and content is as expected
        assert len(responses) == 1
        response = responses[0]
        assert response.status_code == 200
        assert len(response.content) > 10000
        assert response.content == result

    # Verify that the file is retrieved from cache
    with patch.object(
        requests.Session, "get", autospec=True, side_effect=wrapped_get
    ) as mock_get:
        result2 = cached_download_file(
            url, cache_subdir_name="test_cache", cache_root=tmp_path
        )
        mock_get.assert_not_called()
        assert result == result2

    # Force cache refresh and verify ETag handling
    with patch.object(
        requests.Session, "get", autospec=True, side_effect=wrapped_get
    ) as mock_get:
        result3 = cached_download_file(
            url,
            cache_subdir_name="test_cache",
            cache_root=tmp_path,
            dont_check_if_newer_than_seconds=0,
        )
        # Ensure the request is made and the response is 304 Not Modified
        assert len(responses) == 2
        response = responses[1]
        assert response is not None
        mock_get.assert_called_once()
        assert response.status_code == 304
        assert len(response.content) == 0
        assert result == result2 == result3


@contextmanager
def _queued_http_server(
    queued_responses: list[tuple[int, dict[str, str], bytes]],
) -> Generator[tuple[str, list[dict[str, str]]]]:
    received_headers: list[dict[str, str]] = []
    remaining = list(queued_responses)

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            received_headers.append(dict(self.headers))
            status, headers, body = (
                remaining.pop(0) if len(remaining) > 1 else remaining[0]
            )
            self.send_response(status)
            for key, value in headers.items():
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        @override
        def log_message(self, format: str, *args: object) -> None:
            return

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = server.server_address[:2]
        with patch.dict(os.environ, {"NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}):
            yield f"http://{host}:{port}/mapping.json", received_headers
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.mark.parametrize("use_caching_function", [True, False])
@pytest.mark.parametrize("transient_status", [429, 500, 502, 503, 504])
def test_retries_transient_http_errors_before_succeeding(
    tmp_path: Path, use_caching_function: bool, transient_status: int
) -> None:
    with (
        _queued_http_server(
            [
                (transient_status, {}, b"transient error"),
                (200, {"ETag": "v1"}, b"mapping"),
            ]
        ) as (url, received_headers),
        patch.object(Retry, "sleep") as mock_sleep,
    ):
        if use_caching_function:
            result = cached_download_file(
                url, cache_root=tmp_path, cache_subdir_name="mapping"
            )
        else:
            result = uncached_download_file(url)

    assert result == b"mapping"
    assert len(received_headers) == 2
    assert mock_sleep.call_count == 1


def test_retries_preserve_etag_on_cache_refresh(tmp_path: Path) -> None:
    with (
        _queued_http_server(
            [
                (200, {"ETag": "v1"}, b"mapping"),
                (503, {}, b"Backend.max_conn reached"),
                (304, {}, b""),
            ]
        ) as (url, received_headers),
        patch.object(Retry, "sleep") as mock_sleep,
    ):
        cached_download_file(url, cache_root=tmp_path, cache_subdir_name="mapping")
        result = cached_download_file(
            url,
            cache_root=tmp_path,
            cache_subdir_name="mapping",
            dont_check_if_newer_than_seconds=0,
        )

    assert result == b"mapping"
    assert len(received_headers) == 3
    assert mock_sleep.call_count == 1
    assert received_headers[1].get("If-None-Match") == "v1"
    assert received_headers[2].get("If-None-Match") == "v1"


@pytest.mark.parametrize(
    ("status", "headers", "expected_attempts", "expected_sleeps"),
    [
        (404, {}, 1, []),
        (413, {"Retry-After": "7"}, 1, []),
        (503, {}, 6, [1.0, 2.0, 4.0, 8.0]),
        (503, {"Retry-After": "3600"}, 6, [1.0, 2.0, 4.0, 8.0]),
        (429, {"Retry-After": "3600"}, 6, [1.0, 2.0, 4.0, 8.0]),
    ],
)
def test_download_error_retry_limits(
    tmp_path: Path,
    status: int,
    headers: dict[str, str],
    expected_attempts: int,
    expected_sleeps: list[float],
) -> None:
    with (
        _queued_http_server([(status, headers, b"error")]) as (
            url,
            received_headers,
        ),
        patch("urllib3.util.retry.time.sleep") as mock_time_sleep,
        pytest.raises(requests.HTTPError) as exc_info,
    ):
        cached_download_file(url, cache_root=tmp_path, cache_subdir_name="mapping")

    assert exc_info.value.response is not None
    assert exc_info.value.response.status_code == status
    assert len(received_headers) == expected_attempts
    assert [call.args[0] for call in mock_time_sleep.call_args_list] == expected_sleeps
    assert not list(tmp_path.rglob("*.json"))


@pytest.mark.parametrize("retry_after", ["0.5", "-1", "soon"])
def test_retries_malformed_retry_after_header(tmp_path: Path, retry_after: str) -> None:
    with (
        _queued_http_server(
            [
                (503, {"Retry-After": retry_after}, b"Backend.max_conn reached"),
                (200, {"ETag": "v1"}, b"mapping"),
            ]
        ) as (url, received_headers),
        patch("urllib3.util.retry.time.sleep") as mock_time_sleep,
    ):
        result = cached_download_file(
            url, cache_root=tmp_path, cache_subdir_name="mapping"
        )

    assert result == b"mapping"
    assert len(received_headers) == 2
    assert mock_time_sleep.call_count == 0


def test_tls_error_fails_without_retrying(tmp_path: Path) -> None:
    accepted_connections = 0
    done = threading.Event()

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(8)
        listener.settimeout(0.05)
        host, port = listener.getsockname()[:2]

        def serve_non_tls() -> None:
            nonlocal accepted_connections
            while not done.is_set():
                try:
                    conn, _ = listener.accept()
                except OSError:
                    continue
                accepted_connections += 1
                with conn:
                    conn.settimeout(1.0)
                    try:
                        conn.recv(4096)
                        conn.sendall(
                            b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\n\r\n"
                        )
                        while conn.recv(1024):
                            pass
                    except OSError:
                        pass

        thread = threading.Thread(target=serve_non_tls, daemon=True)
        thread.start()
        try:
            url = f"https://{host}:{port}/mapping.json"
            with (
                patch.dict(
                    os.environ, {"NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}
                ),
                patch("urllib3.util.retry.time.sleep") as mock_time_sleep,
                pytest.raises(requests.exceptions.SSLError),
            ):
                cached_download_file(
                    url, cache_root=tmp_path, cache_subdir_name="mapping"
                )
        finally:
            done.set()
            thread.join(timeout=5)

    assert accepted_connections == 1
    assert mock_time_sleep.call_count == 0
    assert not list(tmp_path.rglob("*.json"))


def test_retries_read_timeout_before_succeeding(tmp_path: Path) -> None:
    attempts = 0
    release_stalled_handler = threading.Event()

    class StallingHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            nonlocal attempts
            attempts += 1
            if attempts == 1 and release_stalled_handler.wait(timeout=1.0):
                return
            body = b"mapping"
            try:
                self.send_response(200)
                self.send_header("ETag", "v1")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except OSError:
                return

        @override
        def log_message(self, format: str, *args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), StallingHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = server.server_address[:2]
        url = f"http://{host}:{port}/mapping.json"
        with (
            patch.dict(os.environ, {"NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}),
            patch("conda_lock.lookup_cache.REQUEST_TIMEOUT_SECONDS", (1.0, 0.05)),
            patch.object(Retry, "sleep") as mock_sleep,
        ):
            result = cached_download_file(
                url, cache_root=tmp_path, cache_subdir_name="mapping"
            )
    finally:
        release_stalled_handler.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    assert result == b"mapping"
    assert attempts == 2
    assert mock_sleep.call_count == 1


@pytest.mark.parametrize("concurrency_method", ["multiprocessing", "multithreading"])
def test_concurrent_cached_download_file(
    tmp_path: Path, concurrency_method: Literal["multiprocessing", "multithreading"]
):
    """Test concurrent access to cached_download_file across processes/threads."""
    url = f"https://example.com/test-{concurrency_method}.json"
    num_workers = determine_number_of_workers_in_concurrent_test(concurrency_method)

    # Simple counter object for threading
    class Counter:
        def __init__(self):
            self.value = 0

    manager_context: SyncManager | nullcontext[Any]
    results: mp_Queue[bytes] | queue.Queue[bytes]
    worker_names_emitting_lock_warnings: mp_Queue[str] | queue.Queue[str]
    worker_names_calling_requests_get: mp_Queue[str] | queue.Queue[str]
    request_count: Any
    state_lock: Any
    start_barrier: Any
    all_workers_accounted_for: Any
    accounted_workers: Any
    current_worker_func: Callable[[], BaseProcess] | Callable[[], threading.Thread]
    Worker: type[multiprocessing.Process] | type[threading.Thread]
    worker_name_prefix: str

    if concurrency_method == "multiprocessing":
        # Use multiprocessing Manager to share state between processes
        manager_context = multiprocessing.Manager()
        results = manager_context.Queue()
        worker_names_emitting_lock_warnings = manager_context.Queue()
        worker_names_calling_requests_get = manager_context.Queue()
        request_count = manager_context.Value("i", 0)
        state_lock = manager_context.Lock()
        start_barrier = manager_context.Barrier(num_workers)
        all_workers_accounted_for = manager_context.Event()
        accounted_workers = manager_context.dict()
        current_worker_func = multiprocessing.current_process
        Worker = multiprocessing.Process
        worker_name_prefix = "CachedDownloadFileProcess"
    elif concurrency_method == "multithreading":
        manager_context = nullcontext()
        results = queue.Queue()
        worker_names_emitting_lock_warnings = queue.Queue()
        worker_names_calling_requests_get = queue.Queue()
        request_count = Counter()
        state_lock = threading.Lock()
        start_barrier = threading.Barrier(num_workers)
        all_workers_accounted_for = threading.Event()
        accounted_workers = {}
        current_worker_func = threading.current_thread
        Worker = threading.Thread
        worker_name_prefix = "CachedDownloadFileThread"
    else:
        raise ValueError(f"Invalid concurrency method: {concurrency_method}")

    original_session_get = requests.Session.get
    original_logger_warning = lookup_cache_logger.warning
    patch_in_worker = concurrency_method == "multiprocessing"

    with manager_context:
        # Create and start the workers
        worker_names = [f"{worker_name_prefix}-{i}" for i in range(num_workers)]
        workers = [
            Worker(
                target=_concurrent_download_worker,
                args=(
                    url,
                    num_workers,
                    tmp_path,
                    results,
                    worker_names_emitting_lock_warnings,
                    worker_names_calling_requests_get,
                    request_count,
                    state_lock,
                    start_barrier,
                    all_workers_accounted_for,
                    accounted_workers,
                    current_worker_func,
                    patch_in_worker,
                ),
                name=worker_name,
            )
            for worker_name in worker_names
        ]
        parent_patch_context = (
            nullcontext()
            if patch_in_worker
            else _concurrent_download_patches(
                url,
                num_workers,
                worker_names_emitting_lock_warnings,
                worker_names_calling_requests_get,
                request_count,
                state_lock,
                all_workers_accounted_for,
                accounted_workers,
                current_worker_func,
            )
        )
        with parent_patch_context:
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join()

        assert requests.Session.get is original_session_get
        assert lookup_cache_logger.warning == original_logger_warning

        # Collect results from the queue
        assert results.qsize() == len(workers)
        results_list = []
        while not results.empty():
            results_list.append(results.get())
        assert all(result == b"content" for result in results_list)

        # Collect worker names from queues
        worker_names_calling_requests_get_list = []
        while not worker_names_calling_requests_get.empty():
            worker_names_calling_requests_get_list.append(
                worker_names_calling_requests_get.get()
            )
        worker_names_calling_requests_get_list = sorted(
            worker_names_calling_requests_get_list
        )

        worker_names_emitting_lock_warnings_list = []
        while not worker_names_emitting_lock_warnings.empty():
            worker_names_emitting_lock_warnings_list.append(
                worker_names_emitting_lock_warnings.get()
            )
        worker_names_emitting_lock_warnings_list = sorted(
            worker_names_emitting_lock_warnings_list
        )

        # We expect exactly one worker to have made the request
        request_counts = (
            len(worker_names_calling_requests_get_list),
            len(set(worker_names_calling_requests_get_list)),
            request_count.value,
        )
        expected_request_counts = (1,) * len(request_counts)

        # We expect all non-downloading workers to have emitted timeout warnings
        warning_counts = (
            len(worker_names_emitting_lock_warnings_list),
            len(set(worker_names_emitting_lock_warnings_list)),
        )
        expected_warning_counts = (num_workers - 1,) * len(warning_counts)

        # The worker calling get should be disjoint from the workers emitting timeout
        # warnings.
        workers_timing_out_and_calling_get = len(
            set(worker_names_calling_requests_get_list)
            & set(worker_names_emitting_lock_warnings_list)
        )

        status_message = (
            f"{request_counts=}, {warning_counts=}, {workers_timing_out_and_calling_get=} \n"
            f"{expected_request_counts=}, {expected_warning_counts=}, "
        )

        # Assert that the actual counts match the expected counts
        assert request_counts == expected_request_counts, status_message
        assert workers_timing_out_and_calling_get == 0, status_message
        assert warning_counts == expected_warning_counts, status_message
