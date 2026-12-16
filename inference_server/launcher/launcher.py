#!/usr/bin/env python3
# Copyright 2025 The llm-d Authors.

# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at

# 	http://www.apache.org/licenses/LICENSE-2.0

# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.


"""
vLLM Launcher
"""

import asyncio
import logging
import multiprocessing
import os
import re
import stat
import subprocess
import sys
import uuid
from contextlib import asynccontextmanager
from http import HTTPStatus  # HTTP Status Codes
from typing import Dict, Generator, List, Optional

import psutil
import uvloop
from fastapi import FastAPI, Header, HTTPException, Path, Query
from fastapi.responses import (
    JSONResponse,
    PlainTextResponse,
    Response,
    StreamingResponse,
)
from gputranslator import GpuTranslator
from memory import process_memory, sleep_memory
from pydantic import BaseModel
from vllm.entrypoints.common.cli_args import (
    make_arg_parser,
    validate_parsed_serve_args,
)
from vllm.entrypoints.common.startup import cli_env_setup
from vllm.entrypoints.openai.api_server import run_server
from vllm.utils.argparse_utils import FlexibleArgumentParser

MAX_LOG_RESPONSE_BYTES = 1 * 1024 * 1024  # 1 MB default for API response

# How often, in seconds, stop_async checks whether the processes of an
# instance's process group that it is waiting for are gone.
PROCESS_POLL_INTERVAL = 0.1

_MAX_BROADCASTER_EVENTS = 1000
LOG_FORMAT = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"

logging.basicConfig(level=logging.INFO, format=LOG_FORMAT, force=True)


class LogRangeNotAvailable(Exception):
    """Raised when the requested start_byte is beyond available log content"""

    def __init__(self, start_byte, available_bytes):
        self.start_byte = start_byte
        self.available_bytes = available_bytes
        super().__init__(
            f"start_byte {start_byte} is beyond available content "
            f"({available_bytes} bytes available)"
        )


# Define a the expected JSON structure in dataclass
class VllmConfig(BaseModel):
    options: str
    gpu_uuids: Optional[List[str]] = None
    env_vars: Optional[Dict[str, str]] = None
    annotations: Optional[Dict[str, str]] = None


class WatchEvent(BaseModel):
    """Represents an instance lifecycle event for the watch stream."""

    type: str  # "CREATED", "STOPPED", "DELETED"
    object: dict


class RevisionTooOld(Exception):
    """Raised when a requested watch revision has fallen out of the buffer."""

    def __init__(self, requested: int, oldest: int):
        super().__init__()
        self.requested = requested
        self.oldest = oldest


class EventBroadcaster:
    """Fans out WatchEvents to all connected watchers using asyncio.Condition.

    Each watcher maintains its own cursor (revision) so late joiners can
    catch up with events still in the buffer.
    """

    def __init__(self):
        self._condition = asyncio.Condition()
        self._events: List[WatchEvent] = []
        # Tracks the revision of the most recently published event
        # (0 = no events published yet).  Revision numbers are assigned
        # by the VllmMultiProcessManager; the broadcaster only records them.
        self._revision: int = 0

    @property
    def revision(self) -> int:
        return self._revision

    @property
    def oldest_revision(self) -> int:
        """Exclusive lower bound: events in the buffer have revision
        strictly greater than this value."""
        return self._revision - len(self._events)

    def _append(self, event: WatchEvent):
        """Synchronously buffer event and advance the revision cursor."""
        self._revision = event.object["revision"]
        self._events.append(event)
        if len(self._events) > _MAX_BROADCASTER_EVENTS:
            self._events = self._events[-_MAX_BROADCASTER_EVENTS:]

    async def _notify(self):
        """Acquire condition lock and wake all watchers."""
        async with self._condition:
            self._condition.notify_all()

    async def watch(self, since_revision: int = 0):
        """Async generator that yields WatchEvents as they arrive.

        :param since_revision: Resume from this revision.  Events with
            revision > since_revision are yielded.
        :raises RevisionTooOld: If/When since_revision is older than the
            oldest event still in the buffer.
        """
        oldest = self.oldest_revision
        if since_revision < oldest:
            raise RevisionTooOld(since_revision, oldest)
        pos = since_revision
        while True:
            async with self._condition:
                while pos >= self._revision:
                    await self._condition.wait()
                offset = pos - self.oldest_revision
                if offset < 0:
                    raise RevisionTooOld(pos, self.oldest_revision)
                new_events = self._events[offset:]
                pos = self._revision
            for event in new_events:
                yield event


class HalfMade(Exception):
    """Raised when something other than start is the first op on a VllmInstance"""

    def __init__(self, instance_id):
        super().__init__()
        self.instance_id = instance_id


def dump_process_group(subject: str, pgpid: int, when: str) -> set[psutil.Process]:
    members = []
    ans: set[psutil.Process] = set()
    for proc in psutil.process_iter(attrs=["pid", "ppid", "name", "cmdline"]):
        pid = proc.info["pid"]
        ppid = proc.info["ppid"]
        pname = proc.info["name"]
        cmdline = proc.info["cmdline"]
        if isinstance(cmdline, list) and len(cmdline) > 4:
            # 4 is enough to resolve the mysteries that we have had
            cmdline = cmdline[:4] + ["..."]
        try:
            proc_pg = os.getpgid(pid)
            if proc_pg == pgpid:
                members.append([pid, ppid, pname, cmdline])
                ans.add(proc)
        except OSError as exn:
            logger.debug(
                f"Failed to os.getpgid({pid} {ppid} {pname}), errno={exn.errno}"
            )
        except Exception as exn:
            logger.debug(f"Failed to os.getpgid({pid} {ppid} {pname}), exn={exn}")
    logger.debug(
        "Members of process group for "
        + subject
        + f" ({pgpid}) "
        + when
        + f" are: {members}"
    )
    return ans


async def _await_procs(procs: set[psutil.Process], timeout: float) -> None:
    """psutil.wait_procs(procs, timeout), but sleeping on the event loop.

    Apart from the vLLM process itself, these are not children of the launcher,
    so there is no sentinel fd to watch for them and waiting means polling.
    psutil.wait_procs polls too, only it sleeps on the calling thread between
    checks.  Here a zero timeout makes each check non-blocking, and the sleeping
    is done on the loop.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    alive = list(procs)
    while True:
        _, alive = psutil.wait_procs(alive, timeout=0)
        remaining = deadline - loop.time()
        if not alive or remaining <= 0:
            return
        await asyncio.sleep(min(PROCESS_POLL_INTERVAL, remaining))


class VllmInstance:
    """Represents a single vLLM instance"""

    def __init__(
        self,
        instance_id: str,
        config: VllmConfig,
        gpu_translator: GpuTranslator,
        log_dir: str = "",
        debug_gpu_memory: bool = False,
    ):
        """
        Initialize VllmInstance object
        :param instance_id: Instance id (autogenerated or custom)
        :param config: VllmConfig object
        :param gpu_translator: GpuTranslator object
        :param log_dir: Directory for log files (defaults to /tmp)
        """

        # Check for CUDA device UUIDs and set CUDA_VISIBLE_DEVICES accordingly
        if config.gpu_uuids:
            cuda_indices = []
            for uuid_str in config.gpu_uuids:
                index = gpu_translator.uuid_to_index(uuid_str)
                cuda_indices.append(str(index))
            logger.info(
                f"Translated GPU UUIDs {config.gpu_uuids} to indices {cuda_indices}."
            )

            if config.env_vars is None:
                config.env_vars = {}
            config.env_vars["CUDA_VISIBLE_DEVICES"] = ",".join(cuda_indices)
            logger.info(
                "Set CUDA_VISIBLE_DEVICES to '%s' based on UUIDs.",
                config.env_vars["CUDA_VISIBLE_DEVICES"],
            )

        # Initialize instance variables
        self.instance_id = instance_id
        self.config = config
        self.process: Optional[multiprocessing.Process] = None
        self.last_revision: Optional[int] = None
        self._sentinel_active = False
        self._log_file_path = os.path.join(
            log_dir or "/tmp",
            f"launcher-{os.getpid()}-vllm-{instance_id}.log",
        )
        self.debug_gpu_memory = debug_gpu_memory

    def _make_state(self, status: str) -> dict:
        return {
            "status": status,
            "instance_id": self.instance_id,
            "revision": self.last_revision,
            **self.config.model_dump(exclude_none=True),
        }

    def start(self) -> dict:
        """
        Start this vLLM instance
        :return: Status of the process.
        """
        if self.process and self.process.is_alive():
            return self._make_state("already_running")

        # Create empty log file before spawning the child process
        open(self._log_file_path, "wb").close()

        self.process = multiprocessing.Process(
            target=vllm_kickoff,
            args=(self.config, self._log_file_path, self.debug_gpu_memory),
        )
        self.process.start()

        return self._make_state("started")

    def _stop_steps(self) -> Generator[Optional[set[psutil.Process]], None, dict]:
        """The stop sequence, shared by stop() and stop_async().

        This is a generator so that the sequence is written once while each of
        those does the waiting its own way.  Where it needs a wait it yields what
        to wait for: None for the vLLM process, or a set of processes from its
        process group.  It returns the final state.
        """
        if self.process is None:
            raise HalfMade(self.instance_id)
        if not self.process.is_alive():
            self._cleanup_log_file()
            return self._make_state("not_running")

        vllm_pid = self.process.pid
        assert vllm_pid is not None

        dump_process_group(self.instance_id, vllm_pid, "before process.terminate")
        # psutil.Process hashes according to (PID, create time)
        termd: set[psutil.Process] = {psutil.Process(vllm_pid)}
        killd: set[psutil.Process] = set()

        # Graceful termination — send SIGTERM to the vLLM process,
        # which will propagate shutdown to the EngineCore via vLLM's
        # own cleanup logic.
        try:
            self.process.terminate()
        except psutil.Error as exn:
            logger.error(f"For instance {self.instance_id}, terminate threw {exn}")
        yield None
        rounds = 1
        while rounds < 3:
            remains = dump_process_group(
                self.instance_id, vllm_pid, f"after {rounds} rounds of stopping"
            )
            for proc in remains:
                try:
                    if proc.pid == 1:
                        logger.error(
                            f"Somehow PID 1 got into the process group ({vllm_pid}) of"
                            f" instance {self.instance_id}, excepting it from stopping"
                        )
                    elif proc in killd:
                        logger.info(
                            f"Stopping pid {proc.pid} with SIGKILL AGAIN because"
                            " once was not enough"
                        )
                        proc.kill()
                    elif proc in termd:
                        logger.info(
                            f"Stopping pid {proc.pid} with SIGKILL because"
                            " SIGTERM was not enough"
                        )
                        killd.add(proc)
                        proc.kill()
                    else:
                        logger.info(
                            f"Stopping pid {proc.pid} with SIGTERM because it remains"
                        )
                        termd.add(proc)
                        proc.terminate()
                except psutil.Error as exn:
                    logger.error(
                        f"For instance {self.instance_id},"
                        f" terminate/kill({proc.pid} threw {exn})"
                    )
            yield remains
            rounds = rounds + 1
        finals = dump_process_group(self.instance_id, vllm_pid, "at end of stopping")
        if len(finals) > 0:
            logger.error(
                f"Giving up on stopping processes for instance {self.instance_id},"
                f" {finals} remain"
            )
        self._cleanup_log_file()
        return self._make_state("terminated")

    async def _await_exit(self, timeout: float) -> None:
        """Wait for the vLLM process to exit, using the event loop's own poll.

        The kernel makes the sentinel fd readable when the child exits, and the
        loop is already watching fds; so waiting means adding this one to what the
        loop polls, rather than blocking the loop in a poll of our own the way
        process.join() does (it polls the very same fd internally, on the calling
        thread).  The caller must have removed any other reader for this fd first
        --- asyncio allows only one --- which stop_instance_async does by way of
        cancel_sentinel_watcher().

        Returns when the child has exited or *timeout* has elapsed, whichever
        comes first.
        """
        loop = asyncio.get_running_loop()
        exited = loop.create_future()

        def on_readable():
            if not exited.done():
                exited.set_result(True)

        # If the child is already gone the fd is readable now, and the loop calls
        # on_readable on its next pass; no need to special-case that.
        loop.add_reader(self.process.sentinel, on_readable)
        try:
            await asyncio.wait_for(exited, timeout)
        except TimeoutError:
            pass
        finally:
            loop.remove_reader(self.process.sentinel)

    def stop(self, timeout: int = 10) -> dict:
        """
        Stop existing vLLM instance, blocking the caller.

        The waits block the calling thread; use stop_async() from anything that
        must not block, such as a request handler.
        :param timeout: how long each wait for processes to exit may take,
                        defaults to 10
        :return: a dictionary with the status "terminated"
        """
        steps = self._stop_steps()
        try:
            procs = next(steps)
            while True:
                if procs is None:
                    self.process.join(timeout=timeout)
                else:
                    psutil.wait_procs(procs, timeout=timeout)
                procs = next(steps)
        except StopIteration as done:
            return done.value

    async def stop_async(self, timeout: int = 10) -> dict:
        """
        Stop existing vLLM instance without blocking the event loop.

        Same sequence as stop(); only the waiting differs.  The wait for the vLLM
        process is the loop polling its sentinel fd, and the waits for the rest
        of its process group poll psutil between sleeps on the loop.
        :param timeout: how long each wait for processes to exit may take,
                        defaults to 10
        :return: a dictionary with the status "terminated"
        """
        steps = self._stop_steps()
        try:
            procs = next(steps)
            while True:
                if procs is None:
                    await self._await_exit(timeout)
                    # Reap the child if it has exited.  A zero timeout makes
                    # this a WNOHANG waitpid, which returns at once if the child
                    # is still alive rather than blocking the loop.
                    self.process.join(timeout=0)
                else:
                    await _await_procs(procs, timeout)
                procs = next(steps)
        except StopIteration as done:
            return done.value

    def _on_sentinel_exit(self):
        """Handle process exit detected by the sentinel fd.

        Removes the reader, collects the exit code, and invokes the
        registered *_on_exit_callback(instance_id, exitcode)*.
        """
        loop = asyncio.get_running_loop()
        loop.remove_reader(self.process.sentinel)
        self._sentinel_active = False
        self._on_exit_callback(self.instance_id, self.process.exitcode)

    def start_sentinel_watcher(self, on_exit_callback):
        """Register a sentinel fd on the event loop to detect process exit.

        When the child process terminates, the kernel makes the sentinel fd
        readable.  The handler invokes *on_exit_callback(instance_id, exitcode)*.
        """
        if self.process is None:
            raise HalfMade(self.instance_id)

        self._on_exit_callback = on_exit_callback
        loop = asyncio.get_running_loop()
        loop.add_reader(self.process.sentinel, self._on_sentinel_exit)
        self._sentinel_active = True

    def cancel_sentinel_watcher(self):
        """Remove the sentinel reader if it is still registered."""
        if self._sentinel_active and self.process is not None:
            try:
                loop = asyncio.get_running_loop()
                loop.remove_reader(self.process.sentinel)
            except RuntimeError:
                pass
            self._sentinel_active = False

    def _cleanup_log_file(self):
        """Remove the log file if it exists."""
        try:
            os.unlink(self._log_file_path)
        except FileNotFoundError:
            pass

    def get_status(self) -> dict:
        """
        Returns the status of the process
        :return: Status of the running process.
        """
        if self.process is None:
            raise HalfMade(self.instance_id)
        return self._make_state("running" if self.process.is_alive() else "stopped")

    def get_log_bytes(
        self, start: int | None = 0, end: int | None = None
    ) -> tuple[int, bytes, int]:
        """
        Retrieve log bytes from the child process.
        :param start: First byte to read (inclusive, 0-based) or None for suffix.
        :param end: if start is None then suffix length otherwise
                    Last byte to read (inclusive, must be >= start).
                    None means up to start + MAX_LOG_RESPONSE_BYTES - 1
                    or EOF, whichever comes first; may not be None if start is None.
        :return: (read_start, content_bytes, current_total_log_length)
        :raises LogRangeNotAvailable: If start is beyond available content
        """
        try:
            total = os.path.getsize(self._log_file_path)
        except FileNotFoundError:
            raise LogRangeNotAvailable(start, 0)

        if start is not None and start >= total:
            raise LogRangeNotAvailable(start, total)

        if start is None:
            if end is None:
                raise LogRangeNotAvailable(None, total)
            read_start = max(total - end, 0)
            read_end = total - 1
        elif end is None:
            read_start = start
            read_end = min(start + MAX_LOG_RESPONSE_BYTES - 1, total - 1)
        else:
            read_start = start
            read_end = min(end, total - 1)

        nbytes = read_end - read_start + 1
        with open(self._log_file_path, "rb") as f:
            f.seek(read_start)
            data = f.read(nbytes)
        return (read_start, data, total)


# Multi-instance vLLM process manager
class VllmMultiProcessManager:
    def __init__(
        self,
        mock_gpus: bool = False,
        mock_gpu_count: int = 8,
        node_name: Optional[str] = None,
        namespace: Optional[str] = None,
        log_dir: str = "",
        debug_gpu_memory: bool = False,
    ):
        self.instances: Dict[str, VllmInstance] = {}
        # Per-instance-id locks, reference counted; see _instance_lock.
        self._instance_locks: Dict[str, asyncio.Lock] = {}
        self._instance_lock_users: Dict[str, int] = {}
        self.broadcaster = EventBroadcaster()
        # Monotonically increasing counter owned by the manager.
        # The manager stamps every event before handing it to the
        # broadcaster, so revision assignment is synchronous and
        # race-free with respect to the returned API response.
        self._revision: int = 0
        self.gpu_translator = GpuTranslator(
            mock_gpus=mock_gpus,
            node_name=node_name,
            namespace=namespace,
            mock_gpu_count=mock_gpu_count,
        )
        self.log_dir = log_dir
        self.debug_gpu_memory = debug_gpu_memory

    @property
    def revision(self) -> int:
        return self._revision

    def _next_revision(self) -> int:
        self._revision += 1
        return self._revision

    def _on_instance_stopped(self, instance_id: str, exitcode):
        """Sentinel callback: assign revision and publish a STOPPED event."""
        revision = self._next_revision()
        instance = self.instances[instance_id]
        instance.last_revision = revision
        obj = instance.get_status()
        obj["exit_code"] = exitcode
        event = WatchEvent(type="STOPPED", object=obj)
        self.broadcaster._append(event)
        loop = asyncio.get_running_loop()
        loop.create_task(self.broadcaster._notify())

    def create_instance(self, vllm_config: VllmConfig, instance_id: str) -> dict:
        """Create and start a new vLLM instance, without taking its id's lock.

        For callers with no event loop, such as the synchronous tests.  Request
        handling should use create_instance_async instead.
        """
        if instance_id in self.instances:
            logger.warning(
                "Rejecting request to create vLLM instance: id=%s already exists",
                instance_id,
            )
            raise ValueError(f"Instance with ID {instance_id} already exists")

        logger.info("Accepted request to create vLLM instance with id=%s", instance_id)

        instance = VllmInstance(
            instance_id,
            vllm_config,
            self.gpu_translator,
            self.log_dir,
            self.debug_gpu_memory,
        )
        self.instances[instance_id] = instance

        try:
            instance.start()
        except Exception:
            self.instances.pop(instance_id, None)
            raise

        revision = self._next_revision()
        instance.last_revision = revision
        result = instance.get_status()
        event = WatchEvent(type="CREATED", object=result)
        self.broadcaster._append(event)
        try:
            loop = asyncio.get_running_loop()
            instance.start_sentinel_watcher(self._on_instance_stopped)
            loop.create_task(self.broadcaster._notify())
        except RuntimeError:
            pass  # No running event loop (e.g. in sync tests)
        return result

    @asynccontextmanager
    async def _instance_lock(self, instance_id: str):
        """Serialize the operations that create and destroy one instance.

        Stopping an instance awaits, so other requests are served meanwhile.
        Without this lock a create of the same id could run in the middle of the
        stop: it would be rejected as a duplicate, because the instance being
        stopped is still in self.instances, and then the stop would remove that
        entry anyway.  The lock is per instance id, so operations on different
        instances still proceed concurrently.

        Entries are reference-counted rather than left to accumulate: instance
        ids are one-shot, so a plain dict would grow without bound.  The count
        is safe to keep unguarded because it is only touched between awaits.
        """
        lock = self._instance_locks.setdefault(instance_id, asyncio.Lock())
        self._instance_lock_users[instance_id] = (
            self._instance_lock_users.get(instance_id, 0) + 1
        )
        try:
            async with lock:
                yield
        finally:
            self._instance_lock_users[instance_id] -= 1
            if self._instance_lock_users[instance_id] == 0:
                del self._instance_lock_users[instance_id]
                del self._instance_locks[instance_id]

    def _stop_begin(self, instance_id: str) -> VllmInstance:
        """What stopping an instance does before the waiting.

        Shared by stop_instance and stop_instance_async.
        """
        if instance_id not in self.instances:
            raise KeyError(f"Instance {instance_id} not found")

        instance = self.instances[instance_id]
        instance.cancel_sentinel_watcher()
        return instance

    def _stop_end(self, instance: VllmInstance) -> dict:
        """What stopping an instance does after the waiting.

        Shared by stop_instance and stop_instance_async.
        """
        revision = self._next_revision()
        instance.last_revision = revision
        result = instance.get_status()

        del self.instances[instance.instance_id]

        event = WatchEvent(type="DELETED", object=result)
        self.broadcaster._append(event)
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(self.broadcaster._notify())
        except RuntimeError:
            pass  # No running event loop (e.g. in sync tests)
        return result

    def stop_instance(self, instance_id: str, timeout: int = 10) -> dict:
        """Stop a specific vLLM instance, blocking the caller.

        Kept for callers with no event loop, such as the synchronous tests.
        Request handling should use stop_instance_async instead.
        """
        instance = self._stop_begin(instance_id)
        instance.stop(timeout)
        return self._stop_end(instance)

    async def stop_instance_async(self, instance_id: str, timeout: int = 10) -> dict:
        """Stop a specific vLLM instance without blocking the event loop.

        Waiting for a child to exit takes seconds of wall clock in the good case
        and up to the timeout in the bad one.  Doing that with process.join()
        blocks the calling thread, so on the event loop the launcher answers
        nothing meanwhile -- health probes included -- and the liveness probe the
        controller injects allows each of those only a second before it counts as
        a failure.  stop_async() does its waiting on the loop instead.
        """
        async with self._instance_lock(instance_id):
            instance = self._stop_begin(instance_id)
            try:
                await instance.stop_async(timeout)
            except (Exception, asyncio.CancelledError):
                # _stop_begin cancelled the sentinel watcher; since the instance
                # stays tracked, put it back so its eventual exit is still noticed.
                # That includes being cancelled midway, which CancelledError
                # reports and which is not an Exception.
                instance.start_sentinel_watcher(self._on_instance_stopped)
                raise
            return self._stop_end(instance)

    async def create_instance_async(
        self, vllm_config: VllmConfig, instance_id: Optional[str] = None
    ) -> dict:
        """Create and start a new vLLM instance, under its id's lock.

        :param instance_id: the id to give the instance, or None to generate one.
            A generated id is locked like any other, since nothing guarantees
            that it differs from every id currently locked.
        """
        if instance_id is None:
            instance_id = str(uuid.uuid4())
        async with self._instance_lock(instance_id):
            return self.create_instance(vllm_config, instance_id)

    async def stop_all_instances_async(self, timeout: int = 10) -> dict:
        """Stop every instance, concurrently, and return once there are none.

        That includes instances created while this is in progress.  It works in
        passes: each pass stops, concurrently, the instances that exist when it
        begins, and passes repeat until there are no instances left.  So if
        instances keep being created, this keeps stopping them.

        A pass in which any stop fails is the last: once all of that pass's
        stops have settled, this raises an ExceptionGroup of the failures.  The
        instances that failed to stop are still there, so another pass would not
        get to "none left" either.

        The synchronous version stops instances one after another, so N
        instances cost up to N times the timeout with the launcher unresponsive
        throughout.
        """
        results: list[dict] = []
        while self.instances:
            instance_ids = list(self.instances.keys())
            settled = await asyncio.gather(
                *(
                    self.stop_instance_async(instance_id, timeout)
                    for instance_id in instance_ids
                ),
                return_exceptions=True,
            )
            failures: list[Exception] = []
            for instance_id, outcome in zip(instance_ids, settled):
                if isinstance(outcome, KeyError):
                    continue  # Instance was already removed
                if isinstance(outcome, BaseException) and not isinstance(
                    outcome, Exception
                ):
                    # Cancellation or the like: not a failure to stop, so do
                    # not dress it up as one.
                    raise outcome
                if isinstance(outcome, Exception):
                    logger.error(f"Failed to stop instance {instance_id}: {outcome}")
                    failures.append(outcome)
                    continue
                results.append(outcome)

            if failures:
                # Every instance in the pass got its chance to stop -- that is
                # why this is raised after they all settled rather than at the
                # first failure -- but the caller must not be told the bulk
                # delete succeeded when it did not.
                raise ExceptionGroup(  # noqa: F821 (builtin since 3.11)
                    f"failed to stop {len(failures)} of {len(instance_ids)}"
                    " instance(s)",
                    failures,
                )

        return {
            "status": "all_stopped",
            "stopped_instances": results,
            "total_stopped": len(results),
        }

    def stop_all_instances(self, timeout: int = 10) -> dict:
        """Stop all running vLLM instances"""
        results = []
        instance_ids = list(self.instances.keys())

        for instance_id in instance_ids:
            try:
                result = self.stop_instance(instance_id, timeout)
                results.append(result)
            except KeyError:
                continue  # Instance was already removed

        return {
            "status": "all_stopped",
            "stopped_instances": results,
            "total_stopped": len(results),
        }

    def get_instance_status(self, instance_id: str) -> dict:
        """Get status of a specific instance"""
        if instance_id not in self.instances:
            raise KeyError(f"Instance {instance_id} not found")

        return self.instances[instance_id].get_status()

    def get_all_instances_status(self) -> dict:
        """Get status of all instances"""
        instances_status = []
        running_count = 0

        for instance in self.instances.values():
            status = instance.get_status()
            instances_status.append(status)
            if status["status"] == "running":
                running_count += 1

        return {
            "revision": self._revision,
            "total_instances": len(self.instances),
            "running_instances": running_count,
            "instances": instances_status,
        }

    def list_instances(self) -> List[str]:
        """List all instance IDs"""
        return list(self.instances.keys())

    def get_instance_log_bytes(
        self,
        instance_id: str,
        start: int | None = 0,
        end: int | None = None,
    ) -> tuple[int, bytes, int]:
        """
        Get log bytes from a specific instance.
        :param instance_id: ID of the instance
        :param start: First byte to read (inclusive, 0-based), or None for suffix
        :param end: if start is None then suffix length otherwise
                    Last byte to read (inclusive) or None for default limit
        :return: (read_start, content_bytes, total_file_size)
        :raises LogRangeNotAvailable: If start is beyond available content
        """
        if instance_id not in self.instances:
            raise KeyError(f"Instance {instance_id} not found")
        return self.instances[instance_id].get_log_bytes(start, end)


# Create global manager instance
vllm_manager = VllmMultiProcessManager()

# Setup logging
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(application: FastAPI):
    """Manage application lifecycle: clean up all vLLM instances on shutdown."""
    yield
    logger.info("Launcher shutting down, stopping all vLLM instances...")
    try:
        await vllm_manager.stop_all_instances_async()
    except Exception as e:
        logger.error(f"Failed to stop all vLLM instances on shutdown: {e}")


# Create FastAPI application
app = FastAPI(
    title="Multi-Instance vLLM Management API",
    version="2.0",
    description="REST API for managing multiple vLLM instances",
    lifespan=lifespan,
)


_RANGE_RE = re.compile(r"^bytes=(\d+)?-(\d+)?$")


def parse_range_header(range_header: str) -> tuple[int | None, int | None]:
    """Parse an HTTP Range header value.

    Accepts ``bytes=START-END`` (both inclusive) or ``bytes=START-`` (open-ended)
    or ``bytes=-SUFFIX``.
    Returns ``(start, end_or_suffix)`` where either may be ``None``.

    Raises :class:`ValueError` for unsupported or malformed values
    (e.g. suffix ranges like ``bytes=-0``).
    """
    m = _RANGE_RE.match(range_header)
    if m is None:
        raise ValueError(f"Unsupported or malformed Range header: {range_header}")
    start = int(m.group(1)) if m.group(1) else None
    # group(2) is the end value; absent in open-ended ranges like "bytes=100-"
    end = int(m.group(2)) if m.group(2) else None
    if start is None:
        if end is None:
            raise ValueError("Range must specify start or end_or_suffix")
        if end <= 0:
            raise ValueError(f"Range suffix must be positive, not {end}")
    else:
        if end is not None and end < start:
            raise ValueError(f"Range end ({end}) must be >= start ({start})")
    return (start, end)


############################################################
# Health Endpoint
############################################################
@app.get("/health")
async def health():
    """Health Status"""
    return JSONResponse(content={"status": "OK"}, status_code=HTTPStatus.OK)


######################################################################
# GET INDEX
######################################################################
@app.get("/")
async def index():
    """Root URL response"""
    return JSONResponse(
        content={
            "name": "Multi-Instance vLLM Management API",
            "version": "2.0",
            "endpoints": {
                "index": "GET /",
                "health": "GET /health",
                "create_instance": "POST /v2/vllm/instances",
                "create_named_instance": "PUT /v2/vllm/instances/{instance_id}",
                "delete_instance": "DELETE /v2/vllm/instances/{instance_id}",
                "delete_all_instances": "DELETE /v2/vllm/instances",
                "get_instance_status": "GET /v2/vllm/instances/{instance_id}",
                "get_all_instances": "GET /v2/vllm/instances",
                "get_instance_memory": "GET /v2/vllm/instances/{instance_id}/memory",
                "get_instance_logs": "GET /v2/vllm/instances/{instance_id}/log",
                "watch_instances": "GET /v2/vllm/instances/watch",
                "get_gpu_debug": "GET /v2/gpu-debug",
            },
        },
        status_code=HTTPStatus.OK,
    )


######################################################################
# vLLM MANAGEMENT ENDPOINTS
######################################################################


@app.get("/v2/vllm/instances/watch")
async def watch_instances(
    since: Optional[int] = Query(
        None,
        description="Resume watching from this revision. "
        "If omitted, the stream begins with CREATED events for every "
        "instance that currently exists, followed by live events.",
    ),
):
    """Stream instance lifecycle events as NDJSON (Kubernetes watch-style)."""

    if since is not None:
        oldest = vllm_manager.broadcaster.oldest_revision
        if since < oldest:
            raise HTTPException(
                status_code=HTTPStatus.GONE,
                detail=f"Requested revision {since} is no longer available. "
                f"Oldest available: {oldest}.",
            )

    async def event_stream():
        if since is None:
            # Initial state: emit a CREATED event for every existing instance
            # and start streaming from the current revision.
            start_revision = vllm_manager.revision
            # Take every instance's state before the first yield: each yield
            # lets other requests run, and those can create, stop and delete
            # instances meanwhile.  This is the state as of start_revision.
            states = [
                instance.get_status() for instance in vllm_manager.instances.values()
            ]
            for state in states:
                initial = WatchEvent(
                    type="CREATED",
                    object=state,
                )
                yield initial.model_dump_json() + "\n"
        else:
            start_revision = since

        try:
            async for event in vllm_manager.broadcaster.watch(start_revision):
                yield event.model_dump_json() + "\n"
        except RevisionTooOld:
            return

    return StreamingResponse(
        event_stream(),
        media_type="application/x-ndjson",
        headers={"X-Content-Type-Options": "nosniff"},
    )


@app.post("/v2/vllm/instances")
async def create_vllm_instance(vllm_config: VllmConfig):
    """Create a new vLLM instance with random instance ID"""

    try:
        result = await vllm_manager.create_instance_async(vllm_config)
        return JSONResponse(content=result, status_code=HTTPStatus.CREATED)
    except Exception as e:
        logger.error(f"Failed to create vLLM instance: {e}")
        return PlainTextResponse(
            status_code=HTTPStatus.INTERNAL_SERVER_ERROR, content=str(e)
        )


@app.put("/v2/vllm/instances/{instance_id}")
async def create_id_vllm_instance(
    vllm_config: VllmConfig,
    instance_id: str = Path(..., description="Custom instance ID"),
):
    """Create a new vLLM instance with instance ID"""
    try:
        result = await vllm_manager.create_instance_async(vllm_config, instance_id)
        return JSONResponse(content=result, status_code=HTTPStatus.CREATED)
    except ValueError as e:
        raise HTTPException(status_code=HTTPStatus.CONFLICT, detail=str(e))
    except Exception as e:
        logger.error(f"Failed to create vLLM instance {instance_id}: {e}")
        return PlainTextResponse(
            status_code=HTTPStatus.INTERNAL_SERVER_ERROR, content=str(e)
        )


@app.delete("/v2/vllm/instances/{instance_id}")
async def delete_vllm_instance(
    instance_id: str = Path(..., description="Instance ID to delete")
):
    """Delete a specific vLLM instance"""
    try:
        result = await vllm_manager.stop_instance_async(instance_id)
        return JSONResponse(content=result, status_code=HTTPStatus.OK)
    except KeyError:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND, detail=f"Instance {instance_id} not found"
        )
    except Exception as e:
        logger.error(f"Failed to delete vLLM instance {instance_id}: {e}")
        return PlainTextResponse(
            status_code=HTTPStatus.INTERNAL_SERVER_ERROR, content=str(e)
        )


@app.delete("/v2/vllm/instances")
async def delete_all_vllm_instances():
    """Delete all vLLM instances"""
    try:
        result = await vllm_manager.stop_all_instances_async()
        return JSONResponse(content=result, status_code=HTTPStatus.OK)
    except Exception as e:
        logger.error(f"Failed to delete all vLLM instances: {e}")
        return PlainTextResponse(
            status_code=HTTPStatus.INTERNAL_SERVER_ERROR, content=str(e)
        )


@app.get("/v2/gpu-debug")
async def get_gpu_debug():
    try:
        cp = subprocess.run(
            "nvidia-smi --query-gpu=index,uuid,memory.used --format=csv; nvidia-smi",
            shell=True,
            capture_output=True,
            text=True,
            timeout=20,
        )
    except subprocess.TimeoutExpired:
        logger.error("Timeout trying to use nvidia-smi")
        return PlainTextResponse(
            status_code=HTTPStatus.INTERNAL_SERVER_ERROR,
            content="debugging commands timed out",
        )
    except Exception as exn:
        logger.error(f"Failed to use nvidia-smi, exception {exn}")
        return PlainTextResponse(
            status_code=HTTPStatus.INTERNAL_SERVER_ERROR,
            content=f"Running debug commands threw exception {exn}",
        )
    else:
        return JSONResponse(
            status_code=HTTPStatus.OK,
            content=dict(
                stdout=cp.stdout,
                stderr=cp.stderr,
                returncode=cp.returncode,
            ),
        )


@app.get("/v2/vllm/instances")
async def get_all_vllm_instances(detail: bool = True):
    """
    Get information about all vLLM instances

    Query Parameters:
    - detail: If True (default), returns full status of all instances.
              If False, returns only instance IDs.
    """
    if detail:
        result = vllm_manager.get_all_instances_status()
    else:
        instances = vllm_manager.list_instances()
        result = {
            "revision": vllm_manager.revision,
            "instance_ids": instances,
            "count": len(instances),
        }

    return JSONResponse(content=result, status_code=HTTPStatus.OK)


@app.get("/v2/vllm/instances/{instance_id}")
async def get_vllm_instance_status(
    instance_id: str = Path(..., description="Instance ID")
):
    """Get status of a specific vLLM instance"""
    try:
        result = vllm_manager.get_instance_status(instance_id)
        return JSONResponse(content=result, status_code=HTTPStatus.OK)
    except KeyError:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND, detail=f"Instance {instance_id} not found"
        )


@app.get("/v2/vllm/instances/{instance_id}/memory")
async def get_vllm_instance_memory(instance_id: str):
    """Sample the instance process group and its optional level-1 sleep backups."""
    instance = vllm_manager.instances.get(instance_id)
    if instance is None:
        raise HTTPException(HTTPStatus.NOT_FOUND, f"Instance {instance_id} not found")
    if not instance.process or not instance.process.is_alive():
        raise HTTPException(
            HTTPStatus.CONFLICT, f"Instance {instance_id} is not running"
        )

    pgid = instance.process.pid
    result = await asyncio.to_thread(process_memory, pgid)
    config = instance.config
    plugins = (config.env_vars or {}).get("VLLM_PLUGINS", os.getenv("VLLM_PLUGINS", ""))
    port = (config.annotations or {}).get("inference-port")
    sleep = None
    if port and "fma_memory" in plugins.split(","):
        sleep = await sleep_memory(pgid, port)
    return {
        "instance_id": instance_id,
        **result,
        "host_backup_bytes": sleep.host_backup_bytes if sleep else None,
        "estimated_sleep_additional_bytes": (
            sleep.estimated_sleep_additional_bytes if sleep else None
        ),
    }


@app.get("/v2/vllm/instances/{instance_id}/log")
async def get_vllm_instance_log(
    instance_id: str = Path(..., description="Instance ID"),
    range: str | None = Header(None, alias="Range"),
):
    """
    Get logs from a specific vLLM instance.

    Supports range requests per RFC 9110 §14 (Range Requests).

    Without a Range header the full log (up to 1 MB) is returned with
    200 OK.  With ``Range: bytes=START-END`` or ``Range: bytes=START-``
    or ``Range: bytes=-SUFFIX``
    the requested slice is returned with 206 Partial Content.  In both
    cases the response includes a ``Content-Range`` header indicating the byte range
    and current total log length
    --- except in the case of empty log, when no ``Content-Range`` header is returned.
    """
    try:
        if range is None:
            start, end = 0, None
            partial = False
        else:
            try:
                start, end = parse_range_header(range)
            except ValueError as exc:
                raise HTTPException(status_code=HTTPStatus.BAD_REQUEST, detail=str(exc))
            partial = True

        read_start, data, total = vllm_manager.get_instance_log_bytes(
            instance_id, start, end
        )

        actual_end = read_start + len(data) - 1
        headers = {
            "Accept-Ranges": "bytes",
        }
        if actual_end >= 0:
            headers["Content-Range"] = f"bytes {read_start}-{actual_end}/{total}"
        # There is no valid Content-Range when the file's length is zero
        if partial:
            status_code = HTTPStatus.PARTIAL_CONTENT
        else:
            status_code = HTTPStatus.OK

        return Response(
            content=data,
            status_code=status_code,
            media_type="application/octet-stream",
            headers=headers,
        )
    except KeyError:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND, detail=f"Instance {instance_id} not found"
        )
    except LogRangeNotAvailable as e:
        return Response(
            content=b"",
            status_code=HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE,
            media_type="application/octet-stream",
            headers={"Content-Range": f"bytes */{e.available_bytes}"},
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to get logs for instance {instance_id}: {e}")
        return PlainTextResponse(
            status_code=HTTPStatus.INTERNAL_SERVER_ERROR, content=str(e)
        )


######################################################################
# HELPER FUNCTIONS
######################################################################


def _close_inherited_sockets():
    """Close every socket fd inherited from the parent across fork().

    Iterates /proc/self/fd and uses fstat to identify sockets, leaving
    pipes, regular files, character devices, and anything else
    untouched. fd 0/1/2 are skipped on principle even if they happened
    to be sockets.
    """
    try:
        fd_names = os.listdir("/proc/self/fd")
    except OSError:
        return
    for name in fd_names:
        try:
            fd = int(name)
        except ValueError:
            continue
        if fd <= 2:
            continue
        try:
            if stat.S_ISSOCK(os.fstat(fd).st_mode):
                os.close(fd)
        except OSError:
            # fd was already closed or unstatable; ignore.
            pass


# Function to be executed by the child process
def vllm_kickoff(vllm_config: VllmConfig, log_file_path: str, debug_gpu_memory: bool):
    """
    Child function to kickoff vllm instance
    :param vllm_config: vLLM configuration parameters and env variables
    :param log_file_path: Path to the log file for capturing stdout/stderr
    :param debug_gpu_memory: bool indicating whether to first give evidence of
                             GPU memory usage
    """

    # Isolate this process tree into its own process group so that
    # signals (SIGINT/SIGTERM) sent to the launcher's group do not
    # propagate to the vLLM server or its EngineCore child process.
    os.setpgrp()

    # Close socket fds inherited from the launcher across fork(). The
    # child must not hold duplicate references to uvicorn's listening
    # socket on :8001 nor to any in-flight TCP connections — the kernel
    # keeps a socket open as long as any process has an fd to it, so a
    # leaked client fd in this child wedges the connection long after
    # uvicorn has closed its own end (see issue #550). Pipes (including
    # multiprocessing's parent-child sentinel pipe used by
    # start_sentinel_watcher) and regular files are deliberately left
    # alone.
    _close_inherited_sockets()

    # Redirect stdout and stderr at the OS level using dup2 so that
    # all output (including from vLLM/uvicorn internal logging and any
    # C extensions writing to fd 1/2) is captured in the log file.
    log_fd = os.open(log_file_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    os.dup2(log_fd, sys.stdout.fileno())
    os.dup2(log_fd, sys.stderr.fileno())
    os.close(log_fd)
    sys.stdout = os.fdopen(1, "w")
    sys.stderr = os.fdopen(2, "w")

    # Set env vars in the current process
    if vllm_config.env_vars:
        set_env_vars(vllm_config.env_vars)

    if debug_gpu_memory:
        try:
            cp = subprocess.run(
                "nvidia-smi --query-gpu=index,uuid,memory.used --format=csv"
                "; nvidia-smi",
                shell=True,
                timeout=20,
            )
        except subprocess.TimeoutExpired:
            logger.warning("nvidia-smi timed out")
        except Exception as exn:
            logger.warning(f"Running nvidia-smi threw exception {exn}")
        else:
            logger.info(
                f"Ran nvidia-smi; got returncode={cp.returncode}"
                f", stdout={cp.stdout}, stderr={cp.stderr}"
            )

    cvd = os.getenv("CUDA_VISIBLE_DEVICES", "<unset>")
    logger.info(
        f"VLLM process (PID: {os.getpid()}, CUDA_VISIBLE_DEVICES: {cvd}) starting."
    )

    # prepare args
    receive_args = vllm_config.options.split()

    cli_env_setup()
    parser = FlexibleArgumentParser(
        description="vLLM OpenAI-Compatible RESTful API server."
    )
    parser = make_arg_parser(parser)
    args = parser.parse_args(receive_args)
    validate_parsed_serve_args(args)

    uvloop.run(run_server(args))


# Function to set env variables
def set_env_vars(env_vars: Dict[str, str]):
    """
    Set environment variables from a dictionary
    :param env_vars: Dict with environment var name as keys and string values
    """

    # Set environment variables from a dictionary
    for key, value in env_vars.items():
        os.environ[key] = value


if __name__ == "__main__":
    import argparse

    import uvicorn

    parser = argparse.ArgumentParser(description="vLLM Launcher Service")
    parser.add_argument(
        "--mock-gpus",
        action="store_true",
        help="Enable mock GPU mode for CPU-only testing environments",
    )
    parser.add_argument(
        "--mock-gpu-count",
        type=int,
        default=8,
        help="Number of mock GPUs to create in mock mode (default: 8)",
    )
    parser.add_argument(
        "--host",
        type=str,
        default="0.0.0.0",
        help="Host to bind the server to (default: 0.0.0.0)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8001,
        help="Port to bind the server to (default: 8001)",
    )
    parser.add_argument(
        "--log-level",
        type=str,
        default="info",
        choices=["critical", "error", "warning", "info", "debug"],
        help="Logging level (default: info)",
    )
    parser.add_argument(
        "--debug-gpu-memory",
        type=bool,
        default=False,
        action=argparse.BooleanOptionalAction,
        help="Log info on accelerator memory usage",
    )

    args = parser.parse_args()

    logging.getLogger().setLevel(getattr(logging, args.log_level.upper()))

    # Get node name from environment variable
    node_name = os.getenv("NODE_NAME")
    namespace = os.getenv("NAMESPACE")

    logger.info(
        "Launcher starting with args: mock_gpus=%s, mock_gpu_count=%d"
        ", host=%s, port=%d, log_level=%s, node_name=%s, namespace=%s"
        ", debug_gpu_memory=%s"
        "",
        args.mock_gpus,
        args.mock_gpu_count,
        args.host,
        args.port,
        args.log_level,
        node_name,
        namespace,
        args.debug_gpu_memory,
    )

    # Reinitialize the global manager with mock mode settings
    vllm_manager = VllmMultiProcessManager(
        mock_gpus=args.mock_gpus,
        mock_gpu_count=args.mock_gpu_count,
        node_name=node_name,
        namespace=namespace,
        debug_gpu_memory=args.debug_gpu_memory,
    )

    uvicorn.run(
        app, host=args.host, port=args.port, log_level=args.log_level, log_config=None
    )
