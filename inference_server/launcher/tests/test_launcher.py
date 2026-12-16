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
Unit tests for Multi-Instance vLLM Launcher
Run as:
python -m pytest tests/test_launcher.py -v
"""

import asyncio
import errno
import os
import signal
import sys
import threading
import time
from dataclasses import dataclass
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import psutil
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from gputranslator import GpuTranslator
from memory_plugin.fma_memory import MemoryEndpoint, MemoryWorkerExtension

# Mock vllm before importing launcher
sys.modules["vllm"] = MagicMock()
sys.modules["vllm.utils"] = MagicMock()
sys.modules["vllm.utils.argparse_utils"] = MagicMock()
sys.modules["vllm.entrypoints.openai.api_server"] = MagicMock()
sys.modules["vllm.entrypoints.common.cli_args"] = MagicMock()
sys.modules["vllm.entrypoints.common.startup"] = MagicMock()

# Import the application and classes
from launcher import (  # noqa: E402
    MAX_LOG_RESPONSE_BYTES,
    EventBroadcaster,
    HalfMade,
    LogRangeNotAvailable,
    RevisionTooOld,
    VllmConfig,
    VllmInstance,
    VllmMultiProcessManager,
    WatchEvent,
    app,
    lifespan,
    parse_range_header,
    set_env_vars,
    watch_instances,
)


# Fixtures
@pytest.fixture
def vllm_config():
    """Create a sample VllmConfig for testing"""
    return VllmConfig(
        options="--model test-model --port 8000",
        env_vars={"TEST_VAR": "test_value"},
        annotations={"Foo": "bar"},
    )


@pytest.fixture
def gpu_translator():
    """Create a GPUTranslator for testing"""
    return GpuTranslator()


@pytest.fixture
def vllm_config_no_env():
    """Create a VllmConfig without env vars"""
    return VllmConfig(options="--model test-model --port 8001")


@pytest.fixture
def manager(tmp_path):
    """Create a fresh VllmMultiProcessManager for each test"""
    return VllmMultiProcessManager(log_dir=str(tmp_path))


@pytest.fixture
def client():
    """Create a FastAPI test client"""
    return TestClient(app)


@pytest.fixture
def tmp_log_dir(tmp_path):
    """Provide a temporary directory for log files"""
    return str(tmp_path)


class FakeNoSuchProcess(Exception):
    """Stand-in for psutil.NoSuchProcess."""

    def __init__(self, pid: int) -> None:
        super().__init__(f"process no longer exists (pid={pid})")
        self.pid = pid


@dataclass
class FakeProcEntry:
    """One process in a FakeProcTable.

    `dies_on` is the set of signals that are fatal to this process; see
    FakeProcTable for the three cases that matter here.
    """

    pid: int
    ppid: int
    pgid: int
    name: str
    cmdline: list[str]
    dies_on: frozenset[int]
    create_time: float


class FakeProcess:
    """Stand-in for psutil.Process, delegating to the FakeProcTable it came from.

    Like a real psutil.Process this is a handle on a process that may since
    have exited, and `info` is a snapshot taken when the handle was made.
    Hashes and compares by (pid, create time), just as psutil.Process does:
    VllmInstance.stop() relies on that to recognize, in a later round, a
    process it has already signalled.
    """

    def __init__(
        self,
        table: "FakeProcTable",
        pid: int,
        pgid: int,
        create_time: float,
        info: dict[str, object],
    ) -> None:
        self._table = table
        self.pid = pid
        self.pgid = pgid
        self.create_time = create_time
        self.info = info

    def __hash__(self) -> int:
        return hash((self.pid, self.create_time))

    def __eq__(self, other: object) -> bool:
        return isinstance(other, FakeProcess) and (self.pid, self.create_time) == (
            other.pid,
            other.create_time,
        )

    def __repr__(self) -> str:
        # The launcher logs sets of these when giving up on stopping an
        # instance, and a set formats its elements with repr, so say
        # everything a reader of that log line would want to know.
        return (
            f"FakeProcess(pid={self.pid}, pgid={self.pgid},"
            f" ppid={self.info['ppid']}, name={self.info['name']!r},"
            f" cmdline={self.info['cmdline']!r},"
            f" create_time={self.create_time},"
            f" signals={self._table.signals.get(self.pid)},"
            f" {'alive' if self._table.is_alive(self.pid) else 'gone'})"
        )

    def terminate(self) -> None:
        self._table.deliver(self.pid, signal.SIGTERM)

    def kill(self) -> None:
        self._table.deliver(self.pid, signal.SIGKILL)


class FakeProcTable:
    """A fake process table: as much of one as VllmInstance.stop() looks at.

    Each entry has a pid, a process group, and the set of signals that are
    fatal to it — DIES_ON_SIGTERM for a well-behaved process,
    DIES_ON_SIGKILL for one that ignores SIGTERM, and UNKILLABLE for one
    that ignores both. Signals delivered to each pid are recorded in
    `signals`, so a test can assert on the escalation that stop() performed.

    An instance supplies the `psutil.Process`, `psutil.process_iter`,
    `psutil.wait_procs` and `os.getpgid` that launcher.py calls; the
    `fake_procs` fixture patches them in place of the real ones.
    """

    DIES_ON_SIGTERM = frozenset({signal.SIGTERM, signal.SIGKILL})
    DIES_ON_SIGKILL = frozenset({signal.SIGKILL})
    UNKILLABLE: frozenset[int] = frozenset()

    def __init__(self) -> None:
        self._alive: dict[int, FakeProcEntry] = {}
        self.signals: dict[int, list[int]] = {}
        self._last_create_time = 1000.0

    def add(
        self,
        pid: int,
        *,
        pgid: int | None = None,
        ppid: int = 1,
        name: str = "vllm",
        cmdline: list[str] | None = None,
        dies_on: frozenset[int] = DIES_ON_SIGTERM,
    ) -> None:
        """Add a live process, by default leading a process group of its own."""
        self._last_create_time += 1
        self._alive[pid] = FakeProcEntry(
            pid=pid,
            ppid=ppid,
            pgid=pid if pgid is None else pgid,
            name=name,
            cmdline=["vllm", "serve"] if cmdline is None else cmdline,
            dies_on=dies_on,
            create_time=self._last_create_time,
        )
        self.signals.setdefault(pid, [])

    def is_alive(self, pid: int) -> bool:
        return pid in self._alive

    def deliver(self, pid: int, sig: int) -> None:
        """Deliver `sig` to `pid`, reaping it if that signal is fatal to it."""
        entry = self._alive.get(pid)
        if entry is None:
            return
        self.signals[pid].append(sig)
        if sig in entry.dies_on:
            del self._alive[pid]

    def exit(self, pid: int) -> None:
        """Have `pid` exit of its own accord, as after a slow shutdown."""
        self._alive.pop(pid, None)

    def _handle(self, entry: FakeProcEntry) -> FakeProcess:
        return FakeProcess(
            self,
            entry.pid,
            entry.pgid,
            entry.create_time,
            {
                "pid": entry.pid,
                "ppid": entry.ppid,
                "name": entry.name,
                "cmdline": list(entry.cmdline),
            },
        )

    # The psutil and os surface that launcher.py uses.

    def Process(self, pid: int) -> FakeProcess:
        """Stand in for psutil.Process; named to match it."""
        if pid not in self._alive:
            raise FakeNoSuchProcess(pid)
        return self._handle(self._alive[pid])

    def process_iter(self, attrs: list[str] | None = None) -> list[FakeProcess]:
        return [self._handle(entry) for entry in list(self._alive.values())]

    def wait_procs(
        self, procs, timeout: float | None = None
    ) -> tuple[list[FakeProcess], list[FakeProcess]]:
        """Like psutil.wait_procs, block the calling thread until `procs` are
        gone or `timeout` elapses, so that a test can tell waiting on the event
        loop apart from blocking it."""
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            alive = [proc for proc in procs if proc.pid in self._alive]
            if not alive or (deadline is not None and time.monotonic() >= deadline):
                break
            time.sleep(0.01)
        gone = [proc for proc in procs if proc not in alive]
        return gone, alive

    def getpgid(self, pid: int) -> int:
        entry = self._alive.get(pid)
        if entry is None:
            raise ProcessLookupError(errno.ESRCH, os.strerror(errno.ESRCH))
        return entry.pgid


@pytest.fixture
def fake_procs():
    """Replace the process-table calls that VllmInstance.stop() makes.

    Yields the FakeProcTable that stop() will see, so that stopping an
    instance neither depends on nor touches this machine's real processes.
    """
    table = FakeProcTable()
    fake_psutil = SimpleNamespace(
        Process=table.Process,
        process_iter=table.process_iter,
        wait_procs=table.wait_procs,
        NoSuchProcess=FakeNoSuchProcess,
    )
    with (
        patch("launcher.psutil", fake_psutil),
        patch("launcher.os.getpgid", table.getpgid),
    ):
        yield table


# Mock process for testing without actually starting vLLM
class MockProcess:
    def __init__(
        self,
        proc_table: FakeProcTable | None = None,
        pid: int = 12345,
        dies_on: frozenset[int] = FakeProcTable.DIES_ON_SIGTERM,
    ):
        """Stand in for the multiprocessing.Process that runs vllm_kickoff.

        VllmInstance.stop() consults both this handle and the process table
        (through psutil and os.getpgid), so a test that exercises stop()
        passes the FakeProcTable standing in for the latter. This mock then
        keeps the two views consistent: it enters itself in that table,
        leading a process group of its own — the state that vllm_kickoff's
        os.setpgrp() would have established, had this mock not replaced the
        process that runs it — and terminate()/kill() deliver their signal
        there rather than only to this mock's own state. `dies_on` says which
        signals are fatal to that entry.
        """
        self._is_alive = True
        self.terminated = False
        self.killed = False
        self.pid = pid
        self.exitcode = None
        self._proc_table = proc_table
        if proc_table is not None:
            proc_table.add(pid, dies_on=dies_on)
        # sentinel is a readable fd when the process exits
        self._sentinel_r, self._sentinel_w = os.pipe()
        self.sentinel = self._sentinel_r

    def start(self):
        pass

    def is_alive(self):
        return self._is_alive

    def terminate(self):
        self.terminated = True
        self._deliver(signal.SIGTERM, -15)

    def join(self, timeout=None):
        pass

    def kill(self):
        self.killed = True
        self._deliver(signal.SIGKILL, -9)

    def _deliver(self, sig, exitcode):
        """Deliver `sig` the way the OS would: to the process table if this
        mock is wired to one, else straight to this mock's own state."""
        if self._proc_table is not None:
            self._proc_table.deliver(self.pid, sig)
            if self._proc_table.is_alive(self.pid):
                return  # the process ignored the signal
        self._is_alive = False
        self.exitcode = exitcode

    def simulate_exit(self, exitcode=0):
        """Simulate process termination by making sentinel fd readable."""
        self._is_alive = False
        self.exitcode = exitcode
        os.write(self._sentinel_w, b"\x00")

    def close_sentinel(self):
        """Clean up pipe fds."""
        for fd in (self._sentinel_r, self._sentinel_w):
            try:
                os.close(fd)
            except OSError:
                pass


# Tests for VllmConfig
class TestVllmConfig:
    def test_vllm_config_with_env_vars(self):
        """Test VllmConfig creation with environment variables"""
        config = VllmConfig(
            options="--model test --port 8000",
            gpu_uuids=["uuid1", "uuid2"],
            env_vars={"KEY1": "value1", "KEY2": "value2"},
        )
        assert config.options == "--model test --port 8000"
        assert config.gpu_uuids == ["uuid1", "uuid2"]
        assert config.env_vars == {"KEY1": "value1", "KEY2": "value2"}

    def test_vllm_config_without_env_vars(self):
        """Test VllmConfig creation without environment variables"""
        config = VllmConfig(options="--model test --port 8000")
        assert config.options == "--model test --port 8000"
        assert config.gpu_uuids is None
        assert config.env_vars is None


# Tests for VllmInstance
class TestVllmInstance:
    @patch("launcher.multiprocessing.Process")
    def test_instance_creation(self, vllm_config, gpu_translator, tmp_log_dir):
        """Test creating a VllmInstance"""
        instance = VllmInstance(
            "test-id", vllm_config, gpu_translator, log_dir=tmp_log_dir
        )
        assert instance.instance_id == "test-id"
        assert instance.config == vllm_config
        assert instance.process is None

    @patch("launcher.multiprocessing.Process")
    def test_instance_start(
        self, mock_process_class, vllm_config: VllmConfig, gpu_translator, tmp_log_dir
    ):
        """Test starting a vLLM instance"""
        mock_process = MockProcess()
        mock_process_class.return_value = mock_process

        instance = VllmInstance(
            "test-id", vllm_config, gpu_translator, log_dir=tmp_log_dir
        )
        result = instance.start()

        assert result["status"] == "started"
        assert result["instance_id"] == "test-id"
        for key, val in vllm_config.model_dump(exclude_none=True).items():
            assert result[key] == val
        assert os.path.exists(instance._log_file_path)

    @patch("launcher.multiprocessing.Process")
    def test_instance_start_already_running(
        self, mock_process_class, vllm_config: VllmConfig, gpu_translator, tmp_log_dir
    ):
        """Test starting an instance that's already running"""
        mock_process = MockProcess()
        mock_process_class.return_value = mock_process

        instance = VllmInstance(
            "test-id", vllm_config, gpu_translator, log_dir=tmp_log_dir
        )
        instance.start()
        result = instance.start()  # Try to start again

        assert result["status"] == "already_running"
        assert result["instance_id"] == "test-id"
        for key, val in vllm_config.model_dump(exclude_none=True).items():
            assert result[key] == val

    @patch("launcher.multiprocessing.Process")
    def test_instance_stop(
        self,
        mock_process_class,
        vllm_config: VllmConfig,
        gpu_translator,
        tmp_log_dir,
        fake_procs,
    ):
        """Test stopping a running instance"""
        mock_process = MockProcess(fake_procs)
        mock_process_class.return_value = mock_process

        instance = VllmInstance(
            "test-id", vllm_config, gpu_translator, log_dir=tmp_log_dir
        )
        instance.start()
        result = instance.stop()

        assert result["status"] == "terminated"
        assert result["instance_id"] == "test-id"
        for key, val in vllm_config.model_dump(exclude_none=True).items():
            assert result[key] == val
        assert mock_process.terminated is True
        # SIGTERM sufficed, so no SIGKILL followed
        assert fake_procs.signals[mock_process.pid] == [signal.SIGTERM]
        assert not fake_procs.is_alive(mock_process.pid)

    @patch("launcher.multiprocessing.Process")
    def test_instance_stop_not_running(self, vllm_config, gpu_translator, tmp_log_dir):
        """Test stopping an instance that's not running"""
        instance = VllmInstance(
            "test-id", vllm_config, gpu_translator, log_dir=tmp_log_dir
        )
        with pytest.raises(HalfMade):
            _ = instance.stop()

    @patch("launcher.multiprocessing.Process")
    def test_instance_force_kill(
        self, mock_process_class, vllm_config, gpu_translator, tmp_log_dir, fake_procs
    ):
        """Test force killing an instance that won't terminate"""
        # The vLLM process ignores SIGTERM, and its process group holds
        # another process (an EngineCore, say) that the launcher has not
        # signalled at all yet.
        mock_process = MockProcess(fake_procs, dies_on=FakeProcTable.DIES_ON_SIGKILL)
        engine_pid = mock_process.pid + 1
        fake_procs.add(
            engine_pid,
            pgid=mock_process.pid,
            ppid=mock_process.pid,
            name="VLLM::EngineCore",
        )
        mock_process_class.return_value = mock_process

        instance = VllmInstance(
            "test-id", vllm_config, gpu_translator, log_dir=tmp_log_dir
        )
        instance.start()
        result = instance.stop()

        assert result["status"] == "terminated"
        # The vLLM process got SIGKILL because SIGTERM was not enough, and
        # the rest of the group got the SIGTERM it had not yet received.
        assert fake_procs.signals[mock_process.pid] == [
            signal.SIGTERM,
            signal.SIGKILL,
        ]
        assert fake_procs.signals[engine_pid] == [signal.SIGTERM]
        assert not fake_procs.is_alive(mock_process.pid)
        assert not fake_procs.is_alive(engine_pid)

    @patch("launcher.multiprocessing.Process")
    def test_instance_get_status(
        self, mock_process_class, vllm_config: VllmConfig, gpu_translator, tmp_log_dir
    ):
        """Test getting instance status"""
        mock_process = MockProcess()
        mock_process_class.return_value = mock_process

        instance = VllmInstance(
            "test-id", vllm_config, gpu_translator, log_dir=tmp_log_dir
        )

        # Running
        instance.start()
        status = instance.get_status()
        assert status["status"] == "running"
        for key, val in vllm_config.model_dump(exclude_none=True).items():
            assert status[key] == val

        # Stopped
        mock_process._is_alive = False
        status = instance.get_status()
        assert status["status"] == "stopped"
        for key, val in vllm_config.model_dump(exclude_none=True).items():
            assert status[key] == val

    @patch("launcher.multiprocessing.Process")
    def test_instance_uuid_to_index_translation(
        self, mock_process_class, gpu_translator, tmp_log_dir
    ):
        """Test that GPU UUIDs are correctly translated to
        indices and CUDA_VISIBLE_DEVICES is set"""
        mock_process = MockProcess()
        mock_process_class.return_value = mock_process

        # Mock the uuid_to_index method to return predictable indices
        test_uuids = ["GPU-uuid-1234", "GPU-uuid-5678", "GPU-uuid-9abc"]
        expected_indices = [0, 2, 3]

        # Create a mock that returns indices based on the UUID
        uuid_to_index_map = dict(zip(test_uuids, expected_indices))
        gpu_translator.uuid_to_index = MagicMock(
            side_effect=lambda uuid: uuid_to_index_map[uuid]
        )

        # Create config with GPU UUIDs
        config = VllmConfig(
            options="--model test-model --port 8000", gpu_uuids=test_uuids
        )

        # Create instance (this triggers UUID translation in __init__)
        instance = VllmInstance("test-id", config, gpu_translator, log_dir=tmp_log_dir)

        # Verify uuid_to_index was called for each UUID
        assert gpu_translator.uuid_to_index.call_count == len(test_uuids)
        for uuid_str in test_uuids:
            gpu_translator.uuid_to_index.assert_any_call(uuid_str)

        # Verify CUDA_VISIBLE_DEVICES was set correctly
        assert "CUDA_VISIBLE_DEVICES" in instance.config.env_vars
        assert instance.config.env_vars["CUDA_VISIBLE_DEVICES"] == "0,2,3"

        # Verify the instance can be started with the translated indices
        result = instance.start()
        assert result["status"] == "started"

    @patch("launcher.multiprocessing.Process")
    def test_instance_uuid_translation_creates_env_vars_if_none(
        self, mock_process_class, gpu_translator, tmp_log_dir
    ):
        """Test that env_vars dict is created when
        gpu_uuids provided but env_vars is None"""
        mock_process = MockProcess()
        mock_process_class.return_value = mock_process

        # Mock uuid_to_index
        gpu_translator.uuid_to_index = MagicMock(side_effect=[1, 3])

        # Create config WITHOUT env_vars but WITH gpu_uuids
        config = VllmConfig(
            options="--model test-model --port 8000",
            gpu_uuids=["GPU-uuid-aaa", "GPU-uuid-bbb"],
        )

        # Verify env_vars is None initially
        assert config.env_vars is None

        # Create instance
        instance = VllmInstance("test-id", config, gpu_translator, log_dir=tmp_log_dir)

        # Verify env_vars was created and CUDA_VISIBLE_DEVICES was set
        assert instance.config.env_vars is not None
        assert instance.config.env_vars["CUDA_VISIBLE_DEVICES"] == "1,3"

    @patch("launcher.multiprocessing.Process")
    def test_instance_uuid_translation_preserves_existing_env_vars(
        self, mock_process_class, gpu_translator, tmp_log_dir
    ):
        """Test that existing env_vars are preserved when adding CUDA_VISIBLE_DEVICES"""
        mock_process = MockProcess()
        mock_process_class.return_value = mock_process

        # Mock uuid_to_index
        gpu_translator.uuid_to_index = MagicMock(return_value=0)

        # Create config with existing env_vars
        existing_env_vars = {"CUSTOM_VAR": "custom_value", "ANOTHER_VAR": "123"}
        config = VllmConfig(
            options="--model test-model --port 8000",
            gpu_uuids=["GPU-uuid-xyz"],
            env_vars=existing_env_vars.copy(),
        )

        # Create instance
        instance = VllmInstance("test-id", config, gpu_translator, log_dir=tmp_log_dir)

        # Verify existing env_vars are preserved
        assert instance.config.env_vars["CUSTOM_VAR"] == "custom_value"
        assert instance.config.env_vars["ANOTHER_VAR"] == "123"
        # And CUDA_VISIBLE_DEVICES was added
        assert instance.config.env_vars["CUDA_VISIBLE_DEVICES"] == "0"

    @patch("launcher.multiprocessing.Process")
    def test_instance_no_uuid_translation_when_gpu_uuids_none(
        self, mock_process_class, gpu_translator, tmp_log_dir
    ):
        """Test that uuid_to_index is not called when gpu_uuids is None"""
        mock_process = MockProcess()
        mock_process_class.return_value = mock_process

        # Mock uuid_to_index to track calls
        gpu_translator.uuid_to_index = MagicMock()

        # Create config WITHOUT gpu_uuids
        config = VllmConfig(
            options="--model test-model --port 8000", env_vars={"SOME_VAR": "value"}
        )

        # Create instance
        instance = VllmInstance("test-id", config, gpu_translator, log_dir=tmp_log_dir)

        # Verify uuid_to_index was NOT called
        gpu_translator.uuid_to_index.assert_not_called()

        # Verify CUDA_VISIBLE_DEVICES was NOT added
        assert "CUDA_VISIBLE_DEVICES" not in instance.config.env_vars


# Tests for VllmMultiProcessManager
class TestVllmMultiProcessManager:
    @patch("launcher.multiprocessing.Process")
    def test_create_instance_auto_id(self, mock_process_class, manager, vllm_config):
        """Test creating instance with auto-generated ID"""
        mock_process = MockProcess()
        mock_process_class.return_value = mock_process

        result = asyncio.run(manager.create_instance_async(vllm_config))

        assert result["status"] == "running"
        assert "instance_id" in result
        assert len(manager.instances) == 1

    @patch("launcher.multiprocessing.Process")
    def test_create_instance_custom_id(self, mock_process_class, manager, vllm_config):
        """Test creating instance with custom ID"""
        mock_process = MockProcess()
        mock_process_class.return_value = mock_process

        result = manager.create_instance(vllm_config, "custom-id")

        assert result["status"] == "running"
        assert result["instance_id"] == "custom-id"
        assert "custom-id" in manager.instances

    @patch("launcher.multiprocessing.Process")
    def test_create_instance_duplicate_id(
        self, mock_process_class, manager, vllm_config
    ):
        """Test creating instance with duplicate ID raises error"""
        mock_process = MockProcess()
        mock_process_class.return_value = mock_process

        manager.create_instance(vllm_config, "duplicate-id")

        with pytest.raises(ValueError, match="already exists"):
            manager.create_instance(vllm_config, "duplicate-id")

    @patch("launcher.multiprocessing.Process")
    def test_stop_instance(self, mock_process_class, manager, vllm_config, fake_procs):
        """Test stopping a specific instance"""
        mock_process = MockProcess(fake_procs)
        mock_process_class.return_value = mock_process

        result = manager.create_instance(vllm_config, "test-id")
        instance_id = result["instance_id"]

        stop_result = manager.stop_instance(instance_id)

        assert stop_result["status"] == "stopped"
        assert instance_id not in manager.instances  # Should be cleaned up

    @patch("launcher.multiprocessing.Process")
    def test_stop_nonexistent_instance(self, mock_process_class, manager):
        """Test stopping instance that doesn't exist"""
        with pytest.raises(KeyError, match="not found"):
            manager.stop_instance("nonexistent-id")

    @patch("launcher.multiprocessing.Process")
    def test_stop_all_instances(
        self, mock_process_class, manager, vllm_config, fake_procs
    ):
        """Test stopping all instances"""
        mock_process = MockProcess(fake_procs)
        mock_process_class.return_value = mock_process

        # Create multiple instances
        manager.create_instance(vllm_config, "id-1")
        manager.create_instance(vllm_config, "id-2")
        manager.create_instance(vllm_config, "id-3")

        result = manager.stop_all_instances()

        assert result["status"] == "all_stopped"
        assert result["total_stopped"] == 3
        assert len(manager.instances) == 0

    @patch("launcher.multiprocessing.Process")
    def test_get_instance_status(
        self, mock_process_class, manager, vllm_config: VllmConfig
    ):
        """Test getting status of specific instance"""
        mock_process = MockProcess()
        mock_process_class.return_value = mock_process

        manager.create_instance(vllm_config, "test-id")
        status = manager.get_instance_status("test-id")

        assert status["status"] == "running"
        assert status["instance_id"] == "test-id"
        for key, val in vllm_config.model_dump(exclude_none=True).items():
            assert status[key] == val

    @patch("launcher.multiprocessing.Process")
    def test_get_instance_status_nonexistent(self, mock_process_class, manager):
        """Test getting status of nonexistent instance"""
        with pytest.raises(KeyError, match="not found"):
            manager.get_instance_status("nonexistent-id")

    @patch("launcher.multiprocessing.Process")
    def test_get_all_instances_status(self, mock_process_class, manager, vllm_config):
        """Test getting status of all instances"""
        mock_process = MockProcess()
        mock_process_class.return_value = mock_process

        manager.create_instance(vllm_config, "id-1")
        manager.create_instance(vllm_config, "id-2")

        status = manager.get_all_instances_status()

        assert status["total_instances"] == 2
        assert status["running_instances"] == 2
        assert len(status["instances"]) == 2
        for inst in status["instances"]:
            for key, val in vllm_config.model_dump(exclude_none=True).items():
                assert inst[key] == val

    @patch("launcher.multiprocessing.Process")
    def test_list_instances(self, mock_process_class, manager, vllm_config):
        """Test listing all instance IDs"""
        mock_process = MockProcess()
        mock_process_class.return_value = mock_process

        manager.create_instance(vllm_config, "id-1")
        manager.create_instance(vllm_config, "id-2")

        instances = manager.list_instances()

        assert len(instances) == 2
        assert "id-1" in instances
        assert "id-2" in instances

    @patch("launcher.multiprocessing.Process")
    def test_get_instance_log_bytes(self, mock_process_class, manager, vllm_config):
        """Test getting log bytes from a specific instance"""
        mock_process = MockProcess()
        mock_process_class.return_value = mock_process

        manager.create_instance(vllm_config, "test-id")

        # Write log data directly to the instance's log file
        instance = manager.instances["test-id"]
        with open(instance._log_file_path, "wb") as f:
            f.write(b"Log line 1Log line 2Log line 3")

        read_start, data, total = manager.get_instance_log_bytes("test-id", start=0)

        assert read_start == 0
        assert isinstance(data, bytes)
        assert b"Log line 1" in data
        assert b"Log line 2" in data
        assert b"Log line 3" in data
        assert total == 30

    @patch("launcher.multiprocessing.Process")
    def test_get_instance_log_bytes_nonexistent(self, mock_process_class, manager):
        """Test getting log bytes from nonexistent instance raises KeyError"""
        with pytest.raises(KeyError, match="not found"):
            manager.get_instance_log_bytes("nonexistent-id")

    @patch("launcher.multiprocessing.Process")
    def test_get_instance_log_bytes_with_end(
        self, mock_process_class, manager, vllm_config
    ):
        """Test that get_instance_log_bytes respects end parameter"""
        mock_process = MockProcess()
        mock_process_class.return_value = mock_process

        manager.create_instance(vllm_config, "test-id")

        # Write log data directly to the instance's log file
        instance = manager.instances["test-id"]
        with open(instance._log_file_path, "wb") as f:
            f.write(b"A" * 60 + b"B" * 60)

        read_start, data, total = manager.get_instance_log_bytes(
            "test-id", start=0, end=99
        )

        assert read_start == 0
        assert isinstance(data, bytes)
        assert len(data) == 100
        assert total == 120


# Tests for stopping without holding up the event loop
class SlowExitProcess:
    """Stand-in for multiprocessing.Process that takes *delay* to exit on SIGTERM.

    Faithful on the two things these tests turn on, and that MockProcess does not
    model: join() blocks the calling thread, and the sentinel fd becomes readable
    when the child exits.  Without both, a test cannot tell waiting on the loop
    apart from blocking it.

    Like MockProcess, it enters itself in the FakeProcTable standing in for the
    process table, leading a process group of its own, and that table is where
    it lives or dies.  SIGTERM is recorded there but is not fatal at once; after
    *delay* the process exits of its own accord.  SIGKILL, which the launcher
    sends through psutil, is fatal at once.
    """

    def __init__(self, delay, proc_table, pid=12345):
        self._delay = delay
        self._proc_table = proc_table
        self.pid = pid
        self.exitcode = None
        self._sentinel_r, self._sentinel_w = os.pipe()
        self.sentinel = self._sentinel_r
        self._timer = None
        proc_table.add(pid, dies_on=FakeProcTable.DIES_ON_SIGKILL)

    def start(self):
        pass

    def terminate(self):
        self._proc_table.deliver(self.pid, signal.SIGTERM)
        self._timer = threading.Timer(self._delay, self._expire)
        self._timer.daemon = True
        self._timer.start()

    def _expire(self):
        """Stand in for the kernel: the process exits, the sentinel turns readable."""
        self._proc_table.exit(self.pid)
        self.exitcode = 0
        try:
            os.write(self._sentinel_w, b"x")
        except OSError:
            pass

    def is_alive(self):
        return self._proc_table.is_alive(self.pid)

    def join(self, timeout=None):
        deadline = time.monotonic() + (timeout if timeout is not None else 3600)
        while self.is_alive() and time.monotonic() < deadline:
            time.sleep(0.01)

    def close(self):
        if self._timer is not None:
            self._timer.cancel()
        for fd in (self._sentinel_r, self._sentinel_w):
            try:
                os.close(fd)
            except OSError:
                pass


# Long enough to measure, short enough to keep the suite quick.
SLOW_EXIT_SECS = 0.3


class TestAsyncStop:
    """Stopping must not hold up the event loop; see PR #751."""

    @patch("launcher.multiprocessing.Process")
    def test_stop_instance_async_leaves_the_loop_running(
        self, mock_process_class, manager, vllm_config, fake_procs
    ):
        """Other coroutines must keep making progress while a stop is in flight."""
        proc = SlowExitProcess(SLOW_EXIT_SECS, fake_procs)
        mock_process_class.return_value = proc

        async def run():
            manager.create_instance(vllm_config, "slow-id")
            ticks = 0

            async def ticker():
                nonlocal ticks
                while True:
                    await asyncio.sleep(0.01)
                    ticks += 1

            task = asyncio.create_task(ticker())
            await manager.stop_instance_async("slow-id")
            task.cancel()
            return ticks

        try:
            ticks = asyncio.run(run())
        finally:
            proc.close()
        # Waiting with a blocking join would leave this at 0.
        assert ticks >= 5, f"event loop only ticked {ticks} times during the stop"

    @patch("launcher.multiprocessing.Process")
    def test_stop_async_waits_for_the_process_group_on_the_loop(
        self, mock_process_class, manager, vllm_config, fake_procs
    ):
        """Waiting for the rest of the process group must not block the loop.

        Those processes have no sentinel fd, so this is a different wait from the
        one test_stop_instance_async_leaves_the_loop_running covers.  Here one of
        them survives everything, so each round of stopping waits out its timeout.
        """
        proc = SlowExitProcess(0.05, fake_procs)
        stuck_pid = proc.pid + 1
        fake_procs.add(
            stuck_pid,
            pgid=proc.pid,
            ppid=proc.pid,
            name="VLLM::EngineCore",
            dies_on=FakeProcTable.UNKILLABLE,
        )
        mock_process_class.return_value = proc
        timeout = 0.2

        async def run():
            manager.create_instance(vllm_config, "stuck-id")
            gaps = []

            async def ticker():
                previous = time.monotonic()
                while True:
                    await asyncio.sleep(0.01)
                    now = time.monotonic()
                    gaps.append(now - previous)
                    previous = now

            task = asyncio.create_task(ticker())
            started = time.monotonic()
            try:
                await manager.stop_instance_async("stuck-id", timeout=timeout)
                elapsed = time.monotonic() - started
                # Let the ticker run once more, so that a stall at the very end
                # of the stop gets recorded too.
                await asyncio.sleep(0.01)
            finally:
                task.cancel()
            return gaps, elapsed

        try:
            gaps, elapsed = asyncio.run(run())
        finally:
            proc.close()

        # Both rounds did wait for the stuck process...
        assert fake_procs.signals[stuck_pid] == [signal.SIGTERM, signal.SIGKILL]
        assert elapsed >= 2 * timeout, f"the stop took only {elapsed:.2f}s"
        # ...but not by blocking the loop, which would show up as a long gap.
        assert max(gaps) < timeout / 2, f"the loop stalled for {max(gaps):.2f}s"

    @pytest.mark.parametrize("generated", [False, True], ids=["named", "generated"])
    @patch("launcher.multiprocessing.Process")
    def test_instance_lock_keeps_a_stop_from_eating_a_later_create(
        self, mock_process_class, generated, manager, vllm_config, fake_procs
    ):
        """A create of the same id must not land inside a stop of that id.

        Without the per-instance lock the create runs while the instance being
        stopped is still in ``self.instances``, so it is rejected as a duplicate
        and then the stop deletes the entry anyway: the caller loses its create
        for no real reason.  That goes for a generated id too, since nothing
        keeps one from coinciding with an id in use; here uuid4 is rigged to
        make it so.
        """
        procs = [
            SlowExitProcess(SLOW_EXIT_SECS, fake_procs, pid) for pid in (12345, 12346)
        ]
        mock_process_class.side_effect = procs

        async def run():
            manager.create_instance(vllm_config, "dup-id")

            async def creator():
                await asyncio.sleep(0.05)  # while the stop is still in flight
                if generated:
                    with patch("launcher.uuid.uuid4", return_value="dup-id"):
                        await manager.create_instance_async(vllm_config)
                else:
                    await manager.create_instance_async(vllm_config, "dup-id")

            await asyncio.gather(manager.stop_instance_async("dup-id"), creator())

        try:
            asyncio.run(run())
        finally:
            for proc in procs:
                proc.close()
        assert manager.instances["dup-id"].process is procs[1]

    @patch("launcher.multiprocessing.Process")
    def test_stop_async_escalates_when_sigterm_is_not_enough(
        self, mock_process_class, manager, vllm_config, fake_procs
    ):
        """stop()'s escalation has to work when the waiting is on the loop, too.

        The counterpart of TestVllmInstance.test_instance_force_kill.
        """
        proc = SlowExitProcess(3600, fake_procs)  # SIGTERM never takes effect
        engine_pid = proc.pid + 1
        fake_procs.add(
            engine_pid,
            pgid=proc.pid,
            ppid=proc.pid,
            name="VLLM::EngineCore",
        )
        mock_process_class.return_value = proc

        async def run():
            manager.create_instance(vllm_config, "stubborn-id")
            await manager.stop_instance_async("stubborn-id", timeout=0.1)

        try:
            asyncio.run(run())
        finally:
            proc.close()

        assert fake_procs.signals[proc.pid] == [signal.SIGTERM, signal.SIGKILL]
        assert fake_procs.signals[engine_pid] == [signal.SIGTERM]
        assert not fake_procs.is_alive(proc.pid)
        assert not fake_procs.is_alive(engine_pid)
        assert manager.instances == {}

    @patch("launcher.multiprocessing.Process")
    def test_stop_all_instances_async_stops_them_concurrently(
        self, mock_process_class, manager, vllm_config, fake_procs
    ):
        """N instances must cost about one stop, not N of them."""
        procs = [
            SlowExitProcess(SLOW_EXIT_SECS, fake_procs, pid)
            for pid in (12345, 12346, 12347)
        ]
        mock_process_class.side_effect = procs

        async def run():
            for instance_id in ("id-1", "id-2", "id-3"):
                manager.create_instance(vllm_config, instance_id)

            started = time.monotonic()
            result = await manager.stop_all_instances_async()
            return result, time.monotonic() - started

        try:
            result, elapsed = asyncio.run(run())
        finally:
            for proc in procs:
                proc.close()
        assert result["total_stopped"] == 3
        assert manager.instances == {}
        # Sequentially this would be ~3x SLOW_EXIT_SECS.
        assert elapsed < 2 * SLOW_EXIT_SECS, f"stopping three took {elapsed:.2f}s"

    @patch("launcher.multiprocessing.Process")
    def test_stop_all_instances_async_stops_instances_created_meanwhile(
        self, mock_process_class, manager, vllm_config, fake_procs
    ):
        """It must return only once no instances are left, late arrivals too."""
        procs = [
            SlowExitProcess(SLOW_EXIT_SECS, fake_procs, pid) for pid in (12345, 12346)
        ]
        mock_process_class.side_effect = procs

        async def run():
            manager.create_instance(vllm_config, "early-id")

            async def creator():
                await asyncio.sleep(0.05)  # while early-id is still stopping
                await manager.create_instance_async(vllm_config, "late-id")

            result, _ = await asyncio.gather(
                manager.stop_all_instances_async(), creator()
            )
            return result

        try:
            result = asyncio.run(run())
        finally:
            for proc in procs:
                proc.close()
        assert manager.instances == {}
        stopped = [state["instance_id"] for state in result["stopped_instances"]]
        assert sorted(stopped) == ["early-id", "late-id"]

    @patch("launcher.multiprocessing.Process")
    def test_stop_all_instances_async_reports_the_ones_that_failed(
        self, mock_process_class, manager, vllm_config, fake_procs
    ):
        """A bulk delete must stop what it can, then admit what it could not.

        Reporting "all_stopped" with a 200 while an instance is still running and
        still tracked would leave the caller with no way to find out.
        """
        procs = [SlowExitProcess(0.05, fake_procs, pid) for pid in (12345, 12346)]
        mock_process_class.side_effect = procs
        failure = RuntimeError("could not stop")

        async def run():
            manager.create_instance(vllm_config, "good-id")
            manager.create_instance(vllm_config, "bad-id")
            manager.instances["bad-id"].stop_async = AsyncMock(side_effect=failure)
            with pytest.raises(ExceptionGroup) as caught:
                await manager.stop_all_instances_async()
            return caught.value

        try:
            group = asyncio.run(run())
        finally:
            for proc in procs:
                proc.close()

        # The failure did not stop the others from being stopped...
        assert "good-id" not in manager.instances
        # ...and the one that failed is still there to be dealt with, and still
        # watched, so that its eventual exit gets reported.
        assert manager.instances["bad-id"]._sentinel_active
        assert group.exceptions == (failure,)

    @patch("launcher.multiprocessing.Process")
    def test_cancelled_stop_keeps_watching_the_instance(
        self, mock_process_class, manager, vllm_config, fake_procs
    ):
        """A stop cancelled midway must leave the instance tracked and watched.

        CancelledError is not an Exception, so it needs handling of its own; if
        the sentinel watcher were not put back, the instance's eventual exit
        would never be reported.
        """
        proc = SlowExitProcess(3600, fake_procs)  # still stopping when cancelled
        mock_process_class.return_value = proc

        async def run():
            manager.create_instance(vllm_config, "cancelled-id")
            task = asyncio.create_task(manager.stop_instance_async("cancelled-id"))
            await asyncio.sleep(0.05)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            return manager.instances["cancelled-id"]._sentinel_active

        try:
            sentinel_active = asyncio.run(run())
        finally:
            proc.close()
        assert sentinel_active

    @patch("launcher.multiprocessing.Process")
    def test_shutdown_stops_instances_concurrently(
        self, mock_process_class, manager, vllm_config, fake_procs
    ):
        """Shutting the launcher down must stop instances concurrently, too."""
        procs = [
            SlowExitProcess(SLOW_EXIT_SECS, fake_procs, pid)
            for pid in (12345, 12346, 12347)
        ]
        mock_process_class.side_effect = procs

        async def run():
            for instance_id in ("id-1", "id-2", "id-3"):
                manager.create_instance(vllm_config, instance_id)
            started = time.monotonic()
            with patch("launcher.vllm_manager", manager):
                async with lifespan(app):
                    pass
            return time.monotonic() - started

        try:
            elapsed = asyncio.run(run())
        finally:
            for proc in procs:
                proc.close()
        assert manager.instances == {}
        # Sequentially this would be ~3x SLOW_EXIT_SECS.
        assert elapsed < 2 * SLOW_EXIT_SECS, f"stopping three took {elapsed:.2f}s"


# Tests for API Endpoints
class TestAPIEndpoints:
    def test_health_endpoint(self, client):
        """Test health check endpoint"""
        response = client.get("/health")
        assert response.status_code == 200
        assert response.json() == {"status": "OK"}

    def test_index_endpoint(self, client):
        """Test index endpoint"""
        response = client.get("/")
        assert response.status_code == 200
        data = response.json()
        assert data["name"] == "Multi-Instance vLLM Management API"
        assert data["version"] == "2.0"
        assert "endpoints" in data
        assert len(data["endpoints"]) == 12
        assert data["endpoints"]["get_instance_memory"] == (
            "GET /v2/vllm/instances/{instance_id}/memory"
        )

    @patch("launcher.vllm_manager")
    def test_create_vllm_instance(self, mock_manager, client, vllm_config):
        """Test creating vLLM instance via API"""
        mock_manager.create_instance_async = AsyncMock(
            return_value={"status": "started", "instance_id": "test-id"}
        )

        response = client.post(
            "/v2/vllm/instances", json={"options": "--model test --port 8000"}
        )

        assert response.status_code == 201
        data = response.json()
        assert data["status"] == "started"
        assert "instance_id" in data

    @patch("launcher.vllm_manager")
    def test_create_id_vllm_instance(self, mock_manager, client):
        """Test creating vLLM instance with custom ID via API"""
        mock_manager.create_instance_async = AsyncMock(
            return_value={"status": "started", "instance_id": "custom-id"}
        )

        response = client.put(
            "/v2/vllm/instances/custom-id", json={"options": "--model test --port 8000"}
        )

        assert response.status_code == 201
        data = response.json()
        assert data["instance_id"] == "custom-id"

    @patch("launcher.vllm_manager")
    def test_create_duplicate_instance(self, mock_manager, client):
        """Test creating instance with duplicate ID returns 409"""
        mock_manager.create_instance_async = AsyncMock(
            side_effect=ValueError("already exists")
        )

        response = client.put(
            "/v2/vllm/instances/duplicate-id",
            json={"options": "--model test --port 8000"},
        )

        assert response.status_code == 409

    @patch("launcher.vllm_manager")
    def test_delete_vllm_instance(self, mock_manager, client):
        """Test deleting vLLM instance via API"""
        mock_manager.stop_instance_async = AsyncMock(
            return_value={"status": "terminated", "instance_id": "test-id"}
        )

        response = client.delete("/v2/vllm/instances/test-id")

        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "terminated"

    @patch("launcher.vllm_manager")
    def test_delete_nonexistent_instance(self, mock_manager, client):
        """Test deleting nonexistent instance returns 404"""
        mock_manager.stop_instance_async = AsyncMock(side_effect=KeyError("not found"))

        response = client.delete("/v2/vllm/instances/nonexistent-id")

        assert response.status_code == 404

    @patch("launcher.vllm_manager")
    def test_delete_all_instances(self, mock_manager, client):
        """Test deleting all instances via API"""
        mock_manager.stop_all_instances_async = AsyncMock(
            return_value={"status": "all_stopped", "stopped_instances": []}
        )

        response = client.delete("/v2/vllm/instances")

        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "all_stopped"

    @patch("launcher.vllm_manager")
    def test_list_instances(self, mock_manager, client):
        """Test listing instances via API"""
        mock_manager.list_instances.return_value = ["id-1", "id-2"]
        mock_manager.revision = 5

        response = client.get("/v2/vllm/instances?detail=False")

        assert response.status_code == 200
        data = response.json()
        assert data["count"] == 2
        assert "id-1" in data["instance_ids"]
        assert data["revision"] == 5

        mock_manager.get_all_instances_status.return_value = {
            "revision": 3,
            "total_instances": 1,
            "running_instances": 1,
            "instances": {
                "status": "running",
                "instance_id": "test-id",
            },
        }

        response = client.get("/v2/vllm/instances?detail=True")

        assert response.status_code == 200
        data = response.json()
        assert data["total_instances"] == 1
        assert data["running_instances"] == 1
        assert data["revision"] == 3

    @patch("launcher.vllm_manager")
    def test_get_instance_status(self, mock_manager, client):
        """Test getting specific instance status via API"""
        mock_manager.get_instance_status.return_value = {
            "status": "running",
            "instance_id": "test-id",
            "options": "--model test-model",
            "gpu_uuids": None,
            "env_vars": {"KEY": "val"},
        }

        response = client.get("/v2/vllm/instances/test-id")

        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "running"
        assert data["options"] == "--model test-model"
        assert data["env_vars"] == {"KEY": "val"}

    @patch("launcher.vllm_manager")
    def test_get_nonexistent_instance_status(self, mock_manager, client):
        """Test getting status of nonexistent instance returns 404"""
        mock_manager.get_instance_status.side_effect = KeyError("not found")

        response = client.get("/v2/vllm/instances/nonexistent-id")

        assert response.status_code == 404

    @patch("launcher.vllm_manager")
    def test_get_instance_logs_endpoint(self, mock_manager, client):
        """Test getting instance logs without Range header returns 200"""
        mock_manager.get_instance_log_bytes.return_value = (
            0,
            b"Log line 1Log line 2Log line 3",
            30,
        )

        response = client.get("/v2/vllm/instances/test-id/log")

        assert response.status_code == 200
        assert response.headers["content-type"] == "application/octet-stream"
        assert response.content == b"Log line 1Log line 2Log line 3"
        assert response.headers["content-range"] == "bytes 0-29/30"
        mock_manager.get_instance_log_bytes.assert_called_once_with("test-id", 0, None)

    @patch("launcher.vllm_manager")
    def test_get_instance_logs_with_range_header(self, mock_manager, client):
        """Test getting instance logs with Range header"""
        mock_manager.get_instance_log_bytes.return_value = (0, b"A" * 5000, 10000)

        response = client.get(
            "/v2/vllm/instances/test-id/log",
            headers={"Range": "bytes=0-4999"},
        )

        assert response.status_code == 206
        mock_manager.get_instance_log_bytes.assert_called_once_with("test-id", 0, 4999)

    @patch("launcher.vllm_manager")
    def test_get_instance_logs_nonexistent_endpoint(self, mock_manager, client):
        """Test getting logs from nonexistent instance returns 404"""
        mock_manager.get_instance_log_bytes.side_effect = KeyError("not found")

        response = client.get("/v2/vllm/instances/nonexistent-id/log")

        assert response.status_code == 404

    @patch("launcher.vllm_manager")
    def test_get_instance_logs_range_not_available(self, mock_manager, client):
        """Test getting logs with start beyond available content returns 416"""
        mock_manager.get_instance_log_bytes.side_effect = LogRangeNotAvailable(
            5000, 1000
        )

        response = client.get(
            "/v2/vllm/instances/test-id/log",
            headers={"Range": "bytes=5000-"},
        )

        assert response.status_code == 416
        assert response.headers["content-range"] == "bytes */1000"

    @patch("launcher.vllm_manager")
    def test_get_instance_logs_partial_content_206(self, mock_manager, client):
        """Test 206 Partial Content with correct Content-Range header"""
        mock_manager.get_instance_log_bytes.return_value = (10, b"ABCDE", 100)

        response = client.get(
            "/v2/vllm/instances/test-id/log",
            headers={"Range": "bytes=10-14"},
        )

        assert response.status_code == 206
        assert response.content == b"ABCDE"
        assert response.headers["content-range"] == "bytes 10-14/100"

    @patch("launcher.vllm_manager")
    def test_get_instance_logs_open_ended_range(self, mock_manager, client):
        """Test open-ended Range: bytes=100-"""
        mock_manager.get_instance_log_bytes.return_value = (100, b"rest of log", 200)

        response = client.get(
            "/v2/vllm/instances/test-id/log",
            headers={"Range": "bytes=100-"},
        )

        assert response.status_code == 206
        mock_manager.get_instance_log_bytes.assert_called_once_with(
            "test-id", 100, None
        )
        assert response.headers["content-range"] == "bytes 100-110/200"

    @patch("launcher.vllm_manager")
    def test_get_instance_logs_invalid_range(self, mock_manager, client):
        """Test malformed Range header returns 400"""
        response = client.get(
            "/v2/vllm/instances/test-id/log",
            headers={"Range": "invalid"},
        )

        assert response.status_code == 400

    @patch("launcher.vllm_manager")
    def test_get_instance_logs_suffix_range_zeroed(self, mock_manager, client):
        """Test suffix range bytes=-500"""
        mock_manager.get_instance_log_bytes.return_value = (0, b"rest of log", 11)

        response = client.get(
            "/v2/vllm/instances/test-id/log",
            headers={"Range": "bytes=-500"},
        )

        assert response.status_code == 206
        mock_manager.get_instance_log_bytes.assert_called_once_with(
            "test-id", None, 500
        )
        assert response.headers["content-range"] == "bytes 0-10/11"


# Tests for VllmInstance log functionality
class TestVllmInstanceLogs:
    def _make_instance(self, gpu_translator, log_dir):
        """Helper to create a VllmInstance without starting a real process"""
        config = VllmConfig(options="--model test --port 8000")
        instance = VllmInstance("test-id", config, gpu_translator, log_dir=log_dir)
        return instance

    def test_get_log_bytes_no_file(self, gpu_translator, tmp_log_dir):
        """Test get_log_bytes raises 416 when log file doesn't exist"""
        instance = self._make_instance(gpu_translator, tmp_log_dir)

        with pytest.raises(LogRangeNotAvailable) as exc_info:
            instance.get_log_bytes()
        assert exc_info.value.available_bytes == 0

    def test_get_log_bytes_empty_file(self, gpu_translator, tmp_log_dir):
        """Test get_log_bytes raises 416 when log file is empty"""
        instance = self._make_instance(gpu_translator, tmp_log_dir)
        open(instance._log_file_path, "wb").close()

        with pytest.raises(LogRangeNotAvailable) as exc_info:
            instance.get_log_bytes()
        assert exc_info.value.available_bytes == 0

    def test_get_log_bytes_with_content(self, gpu_translator, tmp_log_dir):
        """Test get_log_bytes retrieves content from log file"""
        instance = self._make_instance(gpu_translator, tmp_log_dir)
        with open(instance._log_file_path, "wb") as f:
            f.write(b"Log 1Log 2")

        read_start, data, total = instance.get_log_bytes()
        assert read_start == 0
        assert isinstance(data, bytes)
        assert b"Log 1" in data
        assert b"Log 2" in data
        assert total == 10

    def test_get_log_bytes_with_end(self, gpu_translator, tmp_log_dir):
        """Test get_log_bytes respects end parameter"""
        instance = self._make_instance(gpu_translator, tmp_log_dir)
        with open(instance._log_file_path, "wb") as f:
            f.write(b"A" * 50 + b"B" * 50 + b"C" * 50)

        read_start, data, total = instance.get_log_bytes(start=0, end=99)

        assert read_start == 0
        assert isinstance(data, bytes)
        assert len(data) == 100
        assert total == 150

    def test_get_log_bytes_persists_across_calls(self, gpu_translator, tmp_log_dir):
        """Test that log file accumulates across multiple reads"""
        instance = self._make_instance(gpu_translator, tmp_log_dir)

        with open(instance._log_file_path, "wb") as f:
            f.write(b"Hello World")
        read_start, data, total = instance.get_log_bytes(start=0)
        assert read_start == 0
        assert data == b"Hello World"
        assert total == 11

        with open(instance._log_file_path, "ab") as f:
            f.write(b"!")
        read_start, data, total = instance.get_log_bytes(start=0)
        assert read_start == 0
        assert data == b"Hello World!"
        assert total == 12


# Tests for Helper Functions
class TestHelperFunctions:
    def test_set_env_vars(self):
        """Test setting environment variables"""
        test_vars = {
            "TEST_VAR_1": "value1",
            "TEST_VAR_2": "12345",
            "TEST_VAR_3": "True",
        }

        set_env_vars(test_vars)

        assert os.environ["TEST_VAR_1"] == "value1"
        assert os.environ["TEST_VAR_2"] == "12345"
        assert os.environ["TEST_VAR_3"] == "True"

        # Cleanup
        for key in test_vars.keys():
            del os.environ[key]

    def test_max_log_response_bytes_constant(self):
        """Test that MAX_LOG_RESPONSE_BYTES constant is defined"""
        assert MAX_LOG_RESPONSE_BYTES == 1 * 1024 * 1024  # 1 MB


# Tests for VllmInstance file-based log behavior
class TestLogFile:
    """Test suite for VllmInstance file-based log retrieval"""

    def _make_instance(self, gpu_translator, log_dir):
        """Helper to create a VllmInstance without starting a real process"""
        config = VllmConfig(options="--model test --port 8000")
        instance = VllmInstance("test-id", config, gpu_translator, log_dir=log_dir)
        return instance

    def test_basic_retrieval(self, gpu_translator, tmp_log_dir):
        """Test basic log retrieval"""
        instance = self._make_instance(gpu_translator, tmp_log_dir)
        with open(instance._log_file_path, "wb") as f:
            f.write(b"Test message 1Test message 2")

        read_start, data, total = instance.get_log_bytes(start=0)
        assert read_start == 0
        assert isinstance(data, bytes)
        assert b"Test message 1" in data
        assert b"Test message 2" in data
        assert total == 28

    def test_empty_file(self, gpu_translator, tmp_log_dir):
        """Test getting logs from empty file raises 416"""
        instance = self._make_instance(gpu_translator, tmp_log_dir)
        open(instance._log_file_path, "wb").close()

        with pytest.raises(LogRangeNotAvailable) as exc_info:
            instance.get_log_bytes(start=0)
        assert exc_info.value.available_bytes == 0

    def test_end_limit_enforcement(self, gpu_translator, tmp_log_dir):
        """Test that end parameter limits returned bytes"""
        instance = self._make_instance(gpu_translator, tmp_log_dir)
        content = "".join(f"Message {i}" for i in range(10))
        with open(instance._log_file_path, "wb") as f:
            f.write(content.encode("utf-8"))

        read_start, data, total = instance.get_log_bytes(start=0, end=49)
        assert read_start == 0
        assert isinstance(data, bytes)
        assert len(data) == 50

    def test_end_larger_than_content(self, gpu_translator, tmp_log_dir):
        """Test when end is beyond available content (truncates to EOF)"""
        instance = self._make_instance(gpu_translator, tmp_log_dir)
        with open(instance._log_file_path, "wb") as f:
            f.write(b"ShortMessage")

        read_start, data, total = instance.get_log_bytes(start=0, end=9999)
        assert read_start == 0
        assert isinstance(data, bytes)
        assert b"Short" in data
        assert b"Message" in data
        assert total == 12

    def test_unicode_bytes(self, gpu_translator, tmp_log_dir):
        """Test that raw bytes with unicode are returned as-is"""
        instance = self._make_instance(gpu_translator, tmp_log_dir)
        raw = "Hello 世界Test émojis 🚀".encode("utf-8")
        with open(instance._log_file_path, "wb") as f:
            f.write(raw)

        read_start, data, total = instance.get_log_bytes(start=0)
        assert read_start == 0
        assert isinstance(data, bytes)
        assert data == raw
        assert total == len(raw)

    def test_partial_retrieval_with_end(self, gpu_translator, tmp_log_dir):
        """Test that only bytes up to end are returned"""
        instance = self._make_instance(gpu_translator, tmp_log_dir)
        with open(instance._log_file_path, "wb") as f:
            f.write(b"A" * 20 + b"B" * 20 + b"C" * 20)

        read_start, data, total = instance.get_log_bytes(start=0, end=44)
        assert read_start == 0
        assert data == b"A" * 20 + b"B" * 20 + b"C" * 5
        assert total == 60


# Tests for EventBroadcaster
class TestEventBroadcaster:
    """Test suite for the EventBroadcaster pub/sub mechanism."""

    def test_publish_and_watch(self):
        """Published events are yielded by the watch async generator."""

        async def run():
            broadcaster = EventBroadcaster()
            event = WatchEvent(
                type="CREATED",
                object={"instance_id": "abc", "status": "started", "revision": 1},
            )
            broadcaster._append(event)

            received = []
            async for ev in broadcaster.watch(since_revision=0):
                received.append(ev)
                break  # only expect one event
            assert len(received) == 1
            assert received[0].type == "CREATED"
            assert received[0].object["instance_id"] == "abc"
            assert received[0].object["revision"] == 1

        asyncio.run(run())

    def test_publish_tracks_sequential_revisions(self):
        """Broadcaster tracks revision from pre-stamped events."""

        async def run():
            broadcaster = EventBroadcaster()
            for i in range(1, 4):
                broadcaster._append(
                    WatchEvent(type="CREATED", object={"i": i, "revision": i})
                )
            assert broadcaster.revision == 3
            assert broadcaster._events[0].object["revision"] == 1
            assert broadcaster._events[1].object["revision"] == 2
            assert broadcaster._events[2].object["revision"] == 3

        asyncio.run(run())

    def test_multiple_watchers(self):
        """Two concurrent watchers both receive the same events."""

        async def run():
            broadcaster = EventBroadcaster()

            results_a = []
            results_b = []

            async def watcher(results):
                async for ev in broadcaster.watch():
                    results.append(ev)
                    if len(results) == 2:
                        break

            task_a = asyncio.create_task(watcher(results_a))
            task_b = asyncio.create_task(watcher(results_b))

            await asyncio.sleep(0)  # let watchers start

            broadcaster._append(
                WatchEvent(
                    type="CREATED",
                    object={"instance_id": "1", "revision": 1},
                )
            )
            broadcaster._append(
                WatchEvent(
                    type="STOPPED",
                    object={"instance_id": "1", "revision": 2},
                )
            )
            await broadcaster._notify()

            await asyncio.gather(task_a, task_b)

            assert len(results_a) == 2
            assert len(results_b) == 2
            assert results_a[0].type == "CREATED"
            assert results_a[1].type == "STOPPED"

        asyncio.run(run())

    def test_watch_since_revision(self):
        """A watcher joining late catches up from a given revision."""

        async def run():
            broadcaster = EventBroadcaster()
            broadcaster._append(
                WatchEvent(
                    type="CREATED",
                    object={"instance_id": "1", "revision": 1},
                )
            )
            broadcaster._append(
                WatchEvent(
                    type="STOPPED",
                    object={"instance_id": "1", "revision": 2},
                )
            )
            broadcaster._append(
                WatchEvent(
                    type="CREATED",
                    object={"instance_id": "2", "revision": 3},
                )
            )

            received = []
            async for ev in broadcaster.watch(since_revision=1):
                received.append(ev)
                if len(received) == 2:
                    break

            assert len(received) == 2
            assert received[0].type == "STOPPED"
            assert received[0].object["revision"] == 2
            assert received[1].object["instance_id"] == "2"

        asyncio.run(run())

    def test_revision_too_old_raises(self):
        """Requesting a revision older than the buffer raises RevisionTooOld."""

        async def run():
            broadcaster = EventBroadcaster()
            # Fill beyond buffer to force trimming
            for i in range(1, _MAX_BROADCASTER_EVENTS + 11):
                broadcaster._append(
                    WatchEvent(type="CREATED", object={"i": i, "revision": i})
                )

            with pytest.raises(RevisionTooOld) as exc_info:
                async for _ in broadcaster.watch(since_revision=0):
                    pass
            assert exc_info.value.requested == 0
            assert exc_info.value.oldest > 0

        from launcher import _MAX_BROADCASTER_EVENTS

        asyncio.run(run())


# Tests for sentinel watcher
class TestSentinelWatcher:
    """Test suite for VllmInstance sentinel-based process exit detection."""

    def test_sentinel_invokes_callback_on_exit(self, gpu_translator, tmp_log_dir):
        """When a process exits, the sentinel watcher invokes the callback."""

        async def run():
            config = VllmConfig(options="--model test --port 8000")
            instance = VllmInstance("test-id", config, gpu_translator, tmp_log_dir)
            mock_proc = MockProcess()
            instance.process = mock_proc

            callback_calls = []

            def on_exit(instance_id, exitcode):
                callback_calls.append((instance_id, exitcode))

            instance.start_sentinel_watcher(on_exit)
            assert instance._sentinel_active is True

            # Simulate process exit
            mock_proc.simulate_exit(exitcode=-9)

            # Give the event loop a chance to fire the reader callback
            await asyncio.sleep(0.05)

            assert len(callback_calls) == 1
            assert callback_calls[0] == ("test-id", -9)
            assert instance._sentinel_active is False

            mock_proc.close_sentinel()

        asyncio.run(run())

    def test_sentinel_cancelled_on_explicit_stop(self, gpu_translator, tmp_log_dir):
        """When stop is called explicitly, sentinel is cancelled (no callback)."""

        async def run():
            config = VllmConfig(options="--model test --port 8000")
            instance = VllmInstance("test-id", config, gpu_translator, tmp_log_dir)
            mock_proc = MockProcess()
            instance.process = mock_proc
            # Create log file so stop() cleanup doesn't fail
            open(instance._log_file_path, "wb").close()

            callback_calls = []

            instance.start_sentinel_watcher(lambda iid, ec: callback_calls.append(1))
            assert instance._sentinel_active is True

            instance.cancel_sentinel_watcher()
            assert instance._sentinel_active is False

            # No callback should have fired
            assert len(callback_calls) == 0

            mock_proc.close_sentinel()

        asyncio.run(run())


# Tests for watch API endpoint
class TestWatchAPIEndpoint:
    """Test suite for the GET /v2/vllm/instances/watch endpoint."""

    def test_watch_endpoint_content_type(self, client):
        """The watch endpoint returns application/x-ndjson."""
        mock_manager = MagicMock()
        mock_broadcaster = MagicMock()
        mock_manager.revision = 0

        async def mock_watch(since_revision=0):
            yield WatchEvent(
                type="CREATED",
                object={"instance_id": "abc", "status": "started", "revision": 1},
            )

        mock_broadcaster.watch = mock_watch
        mock_manager.broadcaster = mock_broadcaster
        mock_manager.instances = {}

        with patch("launcher.vllm_manager", mock_manager):
            response = client.get("/v2/vllm/instances/watch")
            assert response.status_code == 200
            assert "application/x-ndjson" in response.headers["content-type"]

    def test_watch_with_since_streams_events(self, client):
        """With ?since=N, the stream yields events from that revision."""
        import json

        mock_manager = MagicMock()
        mock_broadcaster = MagicMock()
        mock_broadcaster.oldest_revision = 0

        events = [
            WatchEvent(
                type="STOPPED",
                object={
                    "instance_id": "abc",
                    "status": "stopped",
                    "exit_code": 0,
                    "revision": 2,
                },
            ),
        ]

        async def mock_watch(since_revision=0):
            for ev in events:
                yield ev

        mock_broadcaster.watch = mock_watch
        mock_manager.broadcaster = mock_broadcaster

        with patch("launcher.vllm_manager", mock_manager):
            response = client.get("/v2/vllm/instances/watch?since=1")
            lines = response.text.strip().split("\n")
            assert len(lines) == 1
            event = json.loads(lines[0])
            assert event["type"] == "STOPPED"
            assert "revision" not in event
            assert event["object"]["revision"] == 2

    def test_watch_without_since_sends_initial_state(self, client):
        """Without ?since, existing instances are sent as CREATED first."""
        import json

        mock_manager = MagicMock()
        mock_broadcaster = MagicMock()
        mock_manager.revision = 5

        # No new events from broadcaster
        async def mock_watch(since_revision=0):
            return
            yield  # make it an async generator

        mock_broadcaster.watch = mock_watch

        # One existing instance
        mock_instance = MagicMock()
        mock_instance.get_status.return_value = {
            "status": "running",
            "instance_id": "existing-1",
            "options": "--model test",
            "revision": 3,
        }
        mock_manager.instances = {"existing-1": mock_instance}
        mock_manager.broadcaster = mock_broadcaster

        with patch("launcher.vllm_manager", mock_manager):
            response = client.get("/v2/vllm/instances/watch")
            lines = response.text.strip().split("\n")
            assert len(lines) == 1
            event = json.loads(lines[0])
            assert event["type"] == "CREATED"
            assert event["object"]["instance_id"] == "existing-1"
            assert event["object"]["revision"] == 3
            assert "revision" not in event

    def test_watch_initial_state_survives_instances_changing(self):
        """Changes made while the initial state is being sent must neither break
        the stream nor show up in it: each yield lets other requests run, and
        the initial state is the state as of the starting revision."""
        import json

        manager = MagicMock()
        manager.revision = 0

        async def no_events(since_revision=0):
            return
            yield  # make it an async generator

        manager.broadcaster.watch = no_events

        def instance(instance_id):
            mock_instance = MagicMock()
            mock_instance.get_status.return_value = {
                "instance_id": instance_id,
                "status": "running",
            }
            return mock_instance

        manager.instances = {"a": instance("a"), "b": instance("b")}

        async def run():
            with patch("launcher.vllm_manager", manager):
                response = await watch_instances(since=None)
                lines = []
                async for line in response.body_iterator:
                    lines.append(line)
                    # What a create interleaved here would do to the dict.
                    manager.instances["c"] = instance("c")
                    # And what a stop interleaved here would do to a status.
                    manager.instances["b"].get_status.return_value = {
                        "instance_id": "b",
                        "status": "stopped",
                    }
                return lines

        events = [json.loads(line) for line in asyncio.run(run())]
        assert [event["object"] for event in events] == [
            {"instance_id": "a", "status": "running"},
            {"instance_id": "b", "status": "running"},
        ]


class TestLogStartOffset:
    """Test suite for log retrieval with start offsets."""

    def _make_instance(self, gpu_translator, log_dir):
        """Helper to create a VllmInstance without starting a real process"""
        config = VllmConfig(options="--model test --port 8000")
        instance = VllmInstance("test-id", config, gpu_translator, log_dir=log_dir)
        return instance

    def test_start_offset(self, gpu_translator, tmp_log_dir):
        """Test that start returns bytes from exact position"""
        instance = self._make_instance(gpu_translator, tmp_log_dir)
        with open(instance._log_file_path, "wb") as f:
            f.write(b"A" * 10 + b"B" * 10 + b"C" * 10)

        read_start, data, total = instance.get_log_bytes(start=15)
        assert read_start == 15
        assert data == b"B" * 5 + b"C" * 10
        assert total == 30

    def test_start_at_message_boundary(self, gpu_translator, tmp_log_dir):
        """Test that start at exact boundary works correctly"""
        instance = self._make_instance(gpu_translator, tmp_log_dir)
        with open(instance._log_file_path, "wb") as f:
            f.write(b"A" * 10 + b"B" * 10 + b"C" * 10)

        read_start, data, total = instance.get_log_bytes(start=10)
        assert read_start == 10
        assert data == b"B" * 10 + b"C" * 10
        assert total == 30

    def test_start_beyond_available_raises_error(self, gpu_translator, tmp_log_dir):
        """Test that start beyond available content raises LogRangeNotAvailable"""
        instance = self._make_instance(gpu_translator, tmp_log_dir)
        with open(instance._log_file_path, "wb") as f:
            f.write(b"A" * 10 + b"B" * 10)

        with pytest.raises(LogRangeNotAvailable) as exc_info:
            instance.get_log_bytes(start=50)

        assert exc_info.value.start_byte == 50
        assert exc_info.value.available_bytes == 20

    def test_start_equal_to_length_raises_error(self, gpu_translator, tmp_log_dir):
        """Test that start equal to file size raises LogRangeNotAvailable"""
        instance = self._make_instance(gpu_translator, tmp_log_dir)
        with open(instance._log_file_path, "wb") as f:
            f.write(b"A" * 10)

        with pytest.raises(LogRangeNotAvailable) as exc_info:
            instance.get_log_bytes(start=10)

        assert exc_info.value.start_byte == 10
        assert exc_info.value.available_bytes == 10

    def test_no_file_with_start_raises_error(self, gpu_translator, tmp_log_dir):
        """Test that requesting logs with start > 0 when no file exists raises"""
        instance = self._make_instance(gpu_translator, tmp_log_dir)

        with pytest.raises(LogRangeNotAvailable) as exc_info:
            instance.get_log_bytes(start=10)

        assert exc_info.value.start_byte == 10
        assert exc_info.value.available_bytes == 0


# Tests for log file cleanup
class TestLogFileCleanup:
    """Test suite for log file cleanup on stop"""

    def _make_instance(self, gpu_translator, log_dir):
        config = VllmConfig(options="--model test --port 8000")
        return VllmInstance("test-id", config, gpu_translator, log_dir=log_dir)

    @patch("launcher.multiprocessing.Process")
    def test_stop_terminated_cleans_up_log_file(
        self, mock_process_class, gpu_translator, tmp_log_dir, fake_procs
    ):
        """Test that stop() removes the log file after terminating"""
        mock_process = MockProcess(fake_procs)
        mock_process_class.return_value = mock_process

        instance = self._make_instance(gpu_translator, tmp_log_dir)
        instance.start()
        assert os.path.exists(instance._log_file_path)

        instance.stop()
        assert not os.path.exists(instance._log_file_path)

    def test_cleanup_missing_file_no_error(self, gpu_translator, tmp_log_dir):
        """Test that _cleanup_log_file does not raise if file doesn't exist"""
        instance = self._make_instance(gpu_translator, tmp_log_dir)
        # Should not raise
        instance._cleanup_log_file()


class TestParseRangeHeader:
    """Tests for the parse_range_header helper function"""

    def test_full_range(self):
        """Test parsing bytes=0-99"""
        assert parse_range_header("bytes=0-99") == (0, 99)

    def test_open_ended_range(self):
        """Test parsing bytes=100-"""
        assert parse_range_header("bytes=100-") == (100, None)

    def test_large_values(self):
        """Test parsing large byte values"""
        assert parse_range_header("bytes=1048576-2097151") == (1048576, 2097151)

    def test_suffix_range(self):
        """Test parsing suffix range bytes=-500"""
        assert parse_range_header("bytes=-500") == (None, 500)

    def test_invalid_unit(self):
        """Test that non-bytes unit raises ValueError"""
        with pytest.raises(ValueError, match="Unsupported or malformed"):
            parse_range_header("items=0-99")

    def test_garbage_input(self):
        """Test that garbage input raises ValueError"""
        with pytest.raises(ValueError, match="Unsupported or malformed"):
            parse_range_header("not-a-range")

    def test_end_less_than_start(self):
        """Test that end < start raises ValueError"""
        with pytest.raises(ValueError, match="must be >= start"):
            parse_range_header("bytes=100-50")


class TestInstanceMemory:
    url = "/v2/vllm/instances/model/memory"

    @pytest.fixture
    def instance(self, manager, vllm_config):
        process = MagicMock(pid=101)
        process.is_alive.return_value = True
        vllm_config.annotations = {"inference-port": "8000"}
        vllm_config.env_vars = {"VLLM_PLUGINS": "other"}
        instance = SimpleNamespace(process=process, config=vllm_config)
        manager.instances["model"] = instance
        with patch("launcher.vllm_manager", manager):
            yield instance

    def test_instance_lifecycle(self, client, instance, manager):
        instance.process.is_alive.return_value = False
        assert client.get(self.url).status_code == 409
        del manager.instances["model"]
        assert client.get(self.url).status_code == 404

    def test_process_group(self, client, instance):
        procs = [MagicMock(pid=i) for i in range(101, 105)]
        for proc in procs:
            proc.memory_full_info.return_value = SimpleNamespace(rss=80, pss=50, uss=20)
        procs[3].memory_full_info.side_effect = psutil.NoSuchProcess(104)
        with (
            patch("memory.psutil.process_iter", return_value=procs),
            patch(
                "memory.os.getpgid", side_effect=lambda pid: 103 if pid == 103 else 101
            ),
            patch("launcher.sleep_memory") as query,
        ):
            data = client.get(self.url).json()
            assert data["processes"] == [
                {"pid": pid, "rss_bytes": 80, "pss_bytes": 50, "uss_bytes": 20}
                for pid in (101, 102)
            ]
            assert data["total_pss_bytes"] == 100
            assert data["host_backup_bytes"] is None
            assert data["estimated_sleep_additional_bytes"] is None
            query.assert_not_called()

            procs[1].memory_full_info.side_effect = psutil.AccessDenied(102)
            procs[1].memory_info.return_value = SimpleNamespace(rss=80)
            data = client.get(self.url).json()
            assert data["processes"][1]["rss_bytes"] == 80
            assert data["processes"][1]["pss_bytes"] is None
            assert data["total_pss_bytes"] is None

    @pytest.mark.parametrize(
        "ranks,expected",
        [([[100, 0], [120, 0]], (220, 0)), ([[100, 0], None], (None, None))],
    )
    def test_endpoint(self, client, instance, ranks, expected):
        instance.config.env_vars = {"VLLM_PLUGINS": "other,fma_memory"}
        server = FastAPI()
        plugin = MemoryEndpoint()
        plugin.attach_router(server)
        engine = AsyncMock()
        args = SimpleNamespace(worker_extension_cls="fma_memory.MemoryWorkerExtension")
        asyncio.run(plugin.init_state(engine, server.state, args))
        assert TestClient(server).get("/plugins/fma_memory").status_code == 403
        engine.collective_rpc.assert_not_awaited()
        transport = httpx.ASGITransport(app=server)
        with (
            patch("memory.psutil.process_iter", return_value=[]),
            patch(
                "memory.httpx.AsyncClient",
                return_value=httpx.AsyncClient(transport=transport),
            ),
            patch("memory_plugin.fma_memory.os.getpgrp", return_value=101),
        ):
            engine.collective_rpc.return_value = ranks
            data = client.get(self.url).json()
            engine.collective_rpc.assert_awaited_once_with("fma_memory")
            assert (
                data["host_backup_bytes"],
                data["estimated_sleep_additional_bytes"],
            ) == expected

    @pytest.mark.parametrize("failure", ["wrong_group", "timeout", "unavailable"])
    def test_unavailable_backup(self, client, instance, failure):
        instance.config.env_vars = {"VLLM_PLUGINS": "fma_memory"}

        def handler(request):
            assert str(request.url) == "http://127.0.0.1:8000/plugins/fma_memory"
            if failure == "timeout":
                raise httpx.ReadTimeout("server busy")
            if failure == "unavailable":
                return httpx.Response(503)
            return httpx.Response(
                200,
                json={
                    "pgid": 102,
                    "host_backup_bytes": 11,
                    "estimated_sleep_additional_bytes": 0,
                },
            )

        with (
            patch("launcher.process_memory", return_value={"total_pss_bytes": 30}),
            patch(
                "memory.httpx.AsyncClient",
                return_value=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
            ),
        ):
            data = client.get(self.url).json()
            assert data["total_pss_bytes"] == 30
            assert data["host_backup_bytes"] is None
            assert data["estimated_sleep_additional_bytes"] is None


def test_sleep_memory_reuses_backups():
    def allocation(tag, size):
        return SimpleNamespace(
            tag=tag, handle=(0, size, 0, 0), cpu_backup_tensor=None, is_asleep=False
        )

    weights = allocation("weights", 100)
    runtime = allocation("runtime", 10)
    graph = allocation("cudagraph", 20)
    kv = allocation("kv_cache", 200)
    allocator = SimpleNamespace(
        pointer_to_data=dict(enumerate([weights, runtime, graph, kv]))
    )
    model = SimpleNamespace(enable_sleep_mode=True, sleep_mode_backend="cumem")
    worker = SimpleNamespace(vllm_config=SimpleNamespace(model_config=model))
    device = MagicMock()
    device.get_mem_allocator_instance.return_value = allocator
    with patch.dict(
        sys.modules, {"vllm.device_allocator": device, "vllm.platforms": MagicMock()}
    ):
        sample = MemoryWorkerExtension.fma_memory
        assert sample(worker) == (0, 130)
        weights.cpu_backup_tensor = SimpleNamespace(nbytes=100)
        weights.is_asleep = True
        assert sample(worker) == (100, 30)
        weights.is_asleep = False
        assert sample(worker) == (100, 30)
        model.sleep_mode_backend = "other"
        assert sample(worker) is None
        model.sleep_mode_backend = "cumem"
        model.enable_sleep_mode = False
        assert sample(worker) is None


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
