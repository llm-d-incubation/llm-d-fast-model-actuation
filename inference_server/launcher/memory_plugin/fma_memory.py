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

"""Read-only observations of vLLM 0.34's CUDA level-1 sleep backups."""

import os

from fastapi import FastAPI, HTTPException, Request


class MemoryWorkerExtension:
    def fma_memory(self):
        from vllm.device_allocator import get_mem_allocator_instance
        from vllm.platforms import current_platform

        model = self.vllm_config.model_config
        if (
            not model.enable_sleep_mode
            or model.sleep_mode_backend != "cumem"
            or not current_platform.is_cuda()
        ):
            return None

        allocated = additional = 0
        # Mirror CuMemBackend.suspend and CuMemAllocator._put_to_sleep.
        # A backup retained across wake_up is reused on the next sleep.
        for data in get_mem_allocator_instance().pointer_to_data.values():
            if data.cpu_backup_tensor is not None:
                allocated += data.cpu_backup_tensor.nbytes
            elif not data.is_asleep and data.tag in ("weights", "runtime", "cudagraph"):
                additional += data.handle[1]
        return allocated, additional


class MemoryEndpoint:
    name = "fma_memory"
    required_tasks = ("generate",)

    async def init_state(self, engine_client, state, args):
        state.fma_memory_engine = (
            engine_client
            if args.worker_extension_cls == "fma_memory.MemoryWorkerExtension"
            else None
        )

    def attach_router(self, app: FastAPI):
        @app.get("/plugins/fma_memory", include_in_schema=False)
        async def memory(request: Request):
            if not request.client or request.client.host != "127.0.0.1":
                raise HTTPException(403, "Launcher access only")
            engine = request.app.state.fma_memory_engine
            if engine is None:
                raise HTTPException(503, "Memory worker extension unavailable")
            workers = await engine.collective_rpc("fma_memory")
            if not workers or None in workers:
                raise HTTPException(503, "Sleep accounting unavailable")
            return {
                "pgid": os.getpgrp(),
                "host_backup_bytes": sum(worker[0] for worker in workers),
                "estimated_sleep_additional_bytes": sum(
                    worker[1] for worker in workers
                ),
            }
