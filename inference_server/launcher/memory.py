# Copyright 2026 The llm-d Authors.

# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at

# 	http://www.apache.org/licenses/LICENSE-2.0

# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""On-demand host memory observations for one Launcher process group."""

import logging
import os

import httpx
import psutil
from pydantic import BaseModel

logger = logging.getLogger(__name__)


class SleepMemory(BaseModel):
    pgid: int
    host_backup_bytes: int
    estimated_sleep_additional_bytes: int


def process_memory(pgid: int) -> dict:
    processes = []
    for proc in psutil.process_iter():
        try:
            if os.getpgid(proc.pid) != pgid:
                continue
            try:
                info = proc.memory_full_info()
            except psutil.AccessDenied:
                info = proc.memory_info()
            processes.append(
                {
                    "pid": proc.pid,
                    "rss_bytes": info.rss,
                    "pss_bytes": getattr(info, "pss", None),
                    "uss_bytes": getattr(info, "uss", None),
                }
            )
        except (psutil.NoSuchProcess, ProcessLookupError):
            continue
    pss = [p["pss_bytes"] for p in processes]
    return {
        "processes": processes,
        "total_pss_bytes": sum(pss) if pss and None not in pss else None,
    }


async def sleep_memory(pgid: int, port: str) -> SleepMemory | None:
    try:
        async with httpx.AsyncClient(trust_env=False, timeout=5) as client:
            response = await client.get(
                f"http://127.0.0.1:{int(port)}/plugins/fma_memory"
            )
            response.raise_for_status()
            snapshot = SleepMemory.model_validate_json(response.content)
    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
        logger.warning("Cannot read sleep memory for process group %d: %s", pgid, exc)
        return None
    # The annotation can refer to another instance, e.g. after port reuse.
    if snapshot.pgid != pgid:
        logger.warning("Memory endpoint does not belong to process group %d", pgid)
        return None
    return snapshot
