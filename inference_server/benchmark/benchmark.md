# Dual-Pods Benchmarking
**Dual-Pods Benchmarking** measures and reports the startup and readiness
latency of model-serving pods within the LLM-D Fast Model Actuation workflow. The
benchmarking itself primarily runs in [llm-d-benchmark](https://github.com/llm-d/llm-d-benchmark).

## Purpose
The goal is to quantify and compare how quickly a model-serving duo (server-requesting
and server-providing pods) becomes available under four different actuation conditions:

- **Cold start (no FMA)**: creating a new vLLM instance without using a launcher
- **Cold start (with launcher)**: DPC creates a new launcher pod, then the DPC commands the launcher to create a new vLLM instance
- **Warm start**: creating a new vLLM instance in an existing launcher pod
- **Hot start**: waking a sleeping vLLM instance on an existing launcher pod

These metrics will guide future optimizations for the **Dual-Pods Controller (DPC)**. Ultimately, the goal
is *high predictability*, which is defined as achieving close to 100% hot-start hit rate
(awakening available, sleeping pods on cluster GPUs) as a function of total inference
server requests for common user scenarios.

FMA benchmarking is also intended to work alongside standard autoscalers. FMA now
integrates with KEDA, so some benchmarking scenarios may involve autoscaler-triggered
scaling, and we want to demonstrate FMA working as an integrated system. See the
[FMA + KEDA guide](https://github.com/llm-d/llm-d/tree/main/guides/fast-model-actuation/fast-model-actuation-keda)
and its [benchmark results](https://github.com/llm-d/llm-d/tree/main/guides/fast-model-actuation/fast-model-actuation-keda/benchmark-results).

## Measurement Layers

FMA benchmarking uses a layered measurement model. Layer 1 is what FMA benchmarks own
directly. Layer 2 bridges actuation to inference readiness (i.e., latency for streaming
inference requests to receive their first response chunk in an FMA-enabled context). Layer 3 is out of FMA's
direct scope but is referenced for completeness and handoff to other frameworks.

| Layer | Focus | Metrics | Measured By |
| ----- | ----- | ------- | ----------- |
| **L1: Actuation** | Requester pod readiness | T_actuation (requester container start to readiness), T_wake (DPC wakes sleeping vLLM instance), Hot_hit_rate (hot-start hits), Warm_hit_rate (warm-start hits), T_cold_launcher (launcher creation to vLLM readiness relay), T_instance_create (DPC instance creation request receipt to instance readiness relay) | llm-d-benchmark new harness |
| **L2: Inference Readiness** | First inference response | T_e2e (requester container start to first inference response), T_first_token (requester ready to first inference response) | llm-d-benchmark nop/inference-perf harness |
| **L3: Steady-State** | Throughput/latency | TPOT (time per output token), throughput, queue depth, KV cache usage, replica stability | llm-d-benchmark |

**Metric definitions:**

- **T_actuation**: Time from the requester's inference-server container start (its `State.Running.StartedAt`) to requester pod readiness (the kubelet's readiness probe on the requester pod succeeds, marking the Pod's Ready condition True). This baseline matches the controller's own `fma_actuation_seconds` metric (as of [#599](https://github.com/llm-d-incubation/llm-d-fast-model-actuation/pull/599)) and, by design, excludes the earlier requester scheduling and container-startup latency. By the readiness point, the DPC has bound the requester to a server-providing pod, verified the vLLM instance is serving, and relayed readiness to the requester. As of v0.8.0, the requester reaches its server-providing pod through a requester-side TCP proxy (New API, the default); a point-in-time A/B measured this proxy's actuation-latency overhead as negligible (see [proxy-overhead-snapshot-v0.8.0-2026-11-20.md](proxy-overhead-snapshot-v0.8.0-2026-11-20.md)). For FMA paths, spans different sub-components depending on the actuation path: hot start (T_wake), warm start (T_instance_create), or cold start with launcher (T_cold_launcher). For the non-FMA cold start, T_actuation is measured directly with no FMA-specific sub-components.
- **T_wake**: Request-response time for the DPC's `/wake_up` call to a sleeping vLLM instance on the server-providing pod. A part of T_actuation when a hot start occurs.
- **Hot_hit_rate**: Fraction of server-requesting Pods that get satisfied by waking a sleeping vLLM instance (hot start).
- **Warm_hit_rate**: Fraction of server-requesting Pods that get satisfied by an existing launcher pod (warm start), avoiding the cost of creating a new launcher pod.
- **T_cold_launcher**: Time from from launcher Pod creation (matching T_launcher_schedule) to the DPC successfully relaying readiness to the requester pod (DPC V5 log: "Successfully relayed the readiness"). A constituent of T_actuation for cold start (with launcher) cases, covering launcher pod scheduling, launcher startup, and vLLM instance creation. Does not include the earlier portion of T_actuation (requester scheduling and DPC reconciliation before the launcher pod is created).
- **T_instance_create**: Time from the launcher receiving a create request (subsecond launcher logging for this instant was added per [#497](https://github.com/llm-d-incubation/llm-d-fast-model-actuation/issues/497)) to the DPC successfully relaying readiness to the requester pod (DPC V5 log: "Successfully relayed the readiness"). Includes the benefit of vLLM module preloading. Applies to both cold start (with launcher) and warm start paths.
- **T_e2e**: Total time from the requester's inference-server container start to first successful inference response (T_actuation + T_first_token), sharing T_actuation's container-start baseline. Spans the full actuation and inference readiness path.
- **T_first_token**: Time from requester pod readiness to receiving the first streamed token from the server-providing pod's vLLM instance (time-to-first-token, post-actuation). Requires streaming inference requests.

**Constituent duration metrics:**

The following metrics break T_cold_launcher and T_instance_create into their constituent durations.
Collecting them requires correlating Kubernetes object timestamps, DPC log messages, and
launcher logs. The enabling DPC and launcher log statements have since been delivered (see
[#495](https://github.com/llm-d-incubation/llm-d-fast-model-actuation/issues/495) and
[#497](https://github.com/llm-d-incubation/llm-d-fast-model-actuation/issues/497)); the
fidelity of each (e.g., delay in retrieving/parsing DPC logs) still needs further evaluation
before they are added to the benchmarking harness.

| Metric | Definition | Observable Via |
| ------ | ---------- | -------------- |
| **T_launcher_schedule** | Launcher pod `creationTimestamp` to `PodScheduled` condition `lastTransitionTime` | Kube pod status |
| **T_launcher_startup** | Launcher pod `PodScheduled` to `Ready` condition `lastTransitionTime` | Kube pod status |
| **T_dpc_react** | Launcher pod `Ready` to DPC issuing `CreateNamedInstance`. Applies to cold start (with launcher) only; it does not include later DPC actions (e.g., updating launcher pod labels/annotations), which occur during instance creation and are captured by T_instance_ready. | DPC logs (the pre-`CreateNamedInstance` log statement was added per [#495](https://github.com/llm-d-incubation/llm-d-fast-model-actuation/issues/495)) |
| **T_instance_ready** | DPC issuing the `CreateNamedInstance` HTTP request to the launcher (the pre-call log was added per [#495](https://github.com/llm-d-incubation/llm-d-fast-model-actuation/issues/495)) to DPC successfully relaying readiness to the requester pod (DPC V5 log: "Successfully relayed the readiness"). Applies to both cold start (with launcher) and warm start paths. | DPC logs + Kube pod status |

Relationships:
- T_cold_launcher ≈ T_launcher_schedule + T_launcher_startup + T_dpc_react + T_instance_ready
- T_instance_create ≈ T_instance_ready (warm start; launcher already Ready, so T_dpc_react does not apply)

**Alternative observability approaches:** As an alternative to DPC log parsing for
T_dpc_react and T_instance_ready, the DPC could emit Prometheus histograms for these
durations, which would be more reliable than log parsing but only provide aggregate
distributions. For per-request correlation across DPC, launcher, and vLLM, distributed
tracing (e.g., OpenTelemetry spans) could be considered.

## Benchmarking Scenarios

| Scenario                           | Description                                                                                                                            |
| ---------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------- |
| **Fast Replica Scale Up**          | As a ModelService Owner, I can scale up the number of active replicas for a variant from 0 to 1 or 1 to N with minimal latency         |
| **Introducing New Variant**        | As a ModelService Owner, I can deploy a newly released variant in anticipation of user requests                                         |
| **Maintenance Planning**           | As a Cluster Operator, I can validate the cluster performance is similar or better after node maintenance schedules and upgrades         |

## Cache State at the Start of Measurement

Cold, warm, and hot describe the actuation path. For each run, record the
starting state of the four caches separately. A new pod can land on a node with
cached image layers and read weight files staged on a shared model volume.

| Actuation path | Model tensors and weight files | CUDA graphs and compilation artifacts | Node-local container images | Linux filesystem page cache |
| -------------- | ------------------------------ | ------------------------------------- | --------------------------- | --------------------------- |
| Cold start (no FMA) | <ul><li>New vLLM process loads weights.</li><li>Weight files may already be on the model volume or in the Hugging Face cache.</li></ul> | <ul><li>New graph capture when enabled.</li><li>May reuse compatible artifacts from the standalone compile-cache mount.</li></ul> | Standalone image layers may already be cached. | Uncontrolled. Earlier reads may have cached weight file pages on this node. |
| Cold start (with launcher) | <ul><li>New vLLM process loads weights.</li><li>Weight files may already be on the launcher volume.</li></ul> | <ul><li>New graph capture when enabled.</li><li>May reuse compatible vLLM and Triton artifacts from the launcher volume.</li></ul> | <ul><li>Launcher image layers may already be cached.</li><li>Requester image layers may already be cached.</li></ul> | Uncontrolled. Earlier reads may have cached weight file pages on this node. |
| Warm start | <ul><li>New vLLM process loads weights.</li><li>Weight files may already be on the launcher volume or in the launcher container's filesystem.</li></ul> | <ul><li>New graph capture when enabled.</li><li>May reuse compatible vLLM and Triton artifacts from either location.</li><li>Launcher has preloaded vLLM modules.</li></ul> | <ul><li>Launcher is already running.</li><li>Requester image layers may already be cached.</li></ul> | Uncontrolled. Earlier reads may have cached weight file pages on this node. |
| Hot start | <ul><li>vLLM instance is asleep before timing.</li><li>Level-1 sleep keeps a host-memory copy of the weights for wake-up.</li></ul> | Wake-up reuses graphs captured before sleep, if available. | <ul><li>Launcher is already running.</li><li>Requester image layers may already be cached.</li></ul> | Uncontrolled. The node may evict pages between model load and wake-up. |

Use the [benchmark defaults](https://github.com/llm-d/llm-d-benchmark/blob/main/config/templates/values/defaults.yaml)
to set up matching cache treatments across arms:

- For launcher-based runs, `fma.mountModelVolume` enables the model mount.
  `fma.modelMountPath` and `fma.modelPvcName` select its path and PVC. The
  launcher template puts `VLLM_CACHE_ROOT` and `TRITON_CACHE_DIR` under that
  path. With `fma.mountModelVolume: false`, a warm start can still reuse
  weights and compilation artifacts left by an earlier vLLM process in the
  same launcher container. Record which files were present before timing starts.
- For the standalone baseline, record the volume selected by
  `standalone.mountModelVolume`, `standalone.modelMountPath`, and
  `standalone.modelPvcName`. Record the compile-cache mount (`vllmCommon.cacheMountPath`)
  separately from the model volume and note whether it is populated. Record
  whether each arm uses eager mode, which skips CUDA graph capture.
- Record the image digests, nodes, and pull policies. An image pull can reuse
  local layers even with `imagePullPolicy: Always`. Mark image and page-cache
  residency as uncontrolled when the recipe leaves them to the node. The
  requester image pull precedes `T_actuation`. In a cold start with a new
  launcher, `T_cold_launcher` includes the launcher's image setup.

### What to Record for Each Benchmark Scenario

- **Fast Replica Scale Up.** Record the cache state for each actuation path and
  the existing replicas before scale-up.
- **Introducing New Variant.** For the cold-cache baseline, start without staged
  weight files or reusable compilation artifacts for the variant. Record any
  pre-staging or artifact reuse in other runs. Record the image and page-cache
  states separately.
- **Maintenance Planning.** Record the cache state before and after maintenance,
  especially if a node or volume was replaced. Match the cache treatment on both
  sides when comparing actuation latency independently of cache changes.


## Benchmarking Matrix

### Actuation Paths (columns)

The columns represent the different paths FMA can take to satisfy a new server-requesting pod,
using the team's established terminology:

| Actuation Path            | What It Measures | Why Included | llm-d-benchmark Config |
| ------------------------- | ---------------- | ------------ | ---------------------- |
| **Cold Start (no FMA)**   | No FMA involvement. Raw Kubernetes deploy-to-ready latency. | Non-FMA baseline that all FMA paths should improve upon. | Standalone spec on the same model and hardware |
| **Cold Start (with launcher)** | No suitable launcher pod exists. The DPC creates a new launcher pod, then commands it to create a new vLLM instance. | Worst-case FMA launcher path, relevant for dynamic situations such as `LauncherConfig` rollouts or newly added nodes where launchers have not yet been populated. | FMA spec with a `LauncherPopulationPolicy` that does not cover the target node |
| **Warm Start**            | A launcher pod already exists and is `Ready`, but no sleeping instance is available. DPC commands the launcher to create a new vLLM instance with module preloading. | Measures the launcher's contribution when no sleeping instance is available. | [Warm-start CI scenario](https://github.com/llm-d/llm-d-benchmark/blob/main/config/scenarios/cicd/ocp-keda-fma-warmstart.yaml) |
| **Hot Start**             | A sleeping vLLM instance exists in a suitable launcher pod. DPC sends `/wake_up`. | Best-case FMA path. Measures sleep-to-wake latency. | [Hot-start CI scenario](https://github.com/llm-d/llm-d-benchmark/blob/main/config/scenarios/cicd/ocp-keda-fma-hotstart.yaml) |

> **Note on simulation:** Any of the above paths can be exercised with mock GPUs
> (`llm-d-inference-sim` image or launcher `--mock-mode`) for CI pipelines and scenario
> prototyping. Simulation is an orthogonal testing mode, not a separate actuation path.
>
> **Note on FMA M2:** FMA Milestone 2 (DPC creating standalone server-providing pods
> without a launcher) is a distinct actuation path from the non-FMA cold start, but is
> not included in the benchmarking matrix. The focus is on M3 (launcher-based) paths.

### Matrix

Cell annotations indicate which measurement layers apply:
- **L1** -- Layer 1 actuation metrics (T_actuation, T_wake, Hot_hit_rate, Warm_hit_rate, T_cold_launcher, T_instance_create)
- **L1+L2** -- Actuation metrics plus inference readiness (T_first_token, T_e2e)
- **L1+L2+L3** -- Actuation metrics plus inference readiness plus steady-state performance (TPOT, throughput, queue depth, KV cache, replica stability)
- **--** -- Not applicable to this combination

| Scenario                           | Cold Start (no FMA) | Cold Start (with launcher) | Warm Start | Hot Start |
| ---------------------------------- | :-----------------: | :------------------------: | :--------: | :-------: |
| **Fast Replica Scale Up**          | L1+L2               | L1+L2                      | L1+L2      | L1+L2     |
| **Introducing New Variant**        | L1+L2               | L1+L2                      | L1+L2      | --        |
| **Maintenance Planning**           | L1+L2+L3            | L1+L2+L3                   | L1+L2+L3   | L1+L2+L3  |


### Scenario Rationale

| FMA Scenario                       | Why Included | llm-d-benchmark Applicability |
| ---------------------------------- | ------------ | ----------------------------- |
| **Fast Replica Scale Up**          | Core FMA value proposition: how fast can the DPC bring replicas online? Directly measures the benefit of sleep/wake and launcher preloading over cold starts. | FMA spec variants with different replica counts |
| **Introducing New Variant**        | Measures actuation latency for a previously unseen model from a cold-cache baseline (see _What to Record for Each Benchmark Scenario_ above), with no sleeping instance for the model. Assumes the launcher population controller (LPC) has already created the needed launchers. Captures the "day 1" deployment experience. | FMA scenario variants with different models and the nop harness for actuation timing |
| **Maintenance Planning**           | Regression baseline: run the same scenarios before and after node maintenance or upgrades. Detects performance regressions in actuation latency. | Run the same FMA scenario before and after maintenance |

## Integration Strategy

### Current State

After installing [llm-d-benchmark](https://github.com/llm-d/llm-d-benchmark), run
this command from the benchmark repository checkout to render the FMA example
before deploying it:

```bash
llmdbenchmark --spec examples/fma --dry-run plan
```

The [FMA specification](https://github.com/llm-d/llm-d-benchmark/blob/main/config/specification/examples/fma.yaml.j2)
selects the scenario and defaults below. Use the same `--spec examples/fma` with
the [benchmark deployment and run steps](https://github.com/llm-d/llm-d-benchmark#deploy-and-benchmark-full-pipeline)
when the plan matches your cluster.

- [**FMA standup step**](https://github.com/llm-d/llm-d-benchmark/blob/main/llmdbenchmark/standup/steps/step_05_fma_deploy.py) -- Standup step that installs FMA CRDs, ClusterRole, and
  the `fma-controllers` Helm chart, then applies a rendered deployment YAML containing
  InferenceServerConfig, LauncherConfig, LauncherPopulationPolicy, and a ReplicaSet
  (starting at 0 replicas). Waits for dual-pod controller and launcher-populator readiness.
- [**FMA nop harness logic**](https://github.com/llm-d/llm-d-benchmark/blob/main/workload/harnesses/fma_functions.py) -- FMA benchmarking logic in the nop harness: scales the `ReplicaSet`
  0->1, watches for requester pods to become Ready and receive the `dual-pods.llm-d.ai/dual`
  label, discovers launcher pods, and measures TTFT (time-to-first-token) via streaming
  `/v1/completions` requests. Iterates per `fma.iterations` config.
- [**FMA example scenario**](https://github.com/llm-d/llm-d-benchmark/blob/main/config/scenarios/examples/fma.yaml) -- Example FMA scenario configuration.
- [**Benchmark defaults**](https://github.com/llm-d/llm-d-benchmark/blob/main/config/templates/values/defaults.yaml) -- FMA settings covering chart
  version, image registry/tags, CRD URLs, dual-pod configuration, launcher configuration,
  and requester resource limits.
- [**Nop results analysis**](https://github.com/llm-d/llm-d-benchmark/blob/main/llmdbenchmark/analysis/scripts/nop-analyze_results.py) -- Analysis script that outputs FMA-specific metrics: TTRR
  (time to requester ready), TTRD (time to requester dual-labeled), TTFT, and TTRD+TTFT.
- **Teardown** -- Ordered cleanup: FMA custom resources (ReplicaSet, InferenceServerConfig,
  LauncherConfig, LauncherPopulationPolicy) first, then the FMA Helm release.

The existing llm-d-benchmark harnesses (nop, inference-perf, vllm-benchmark) can run after
FMA standup to measure L2 and L3 metrics.

### Original Integration Plan

The phases below describe the original plan to extend the initial FMA implementation in [llm-d-benchmark #900](https://github.com/llm-d/llm-d-benchmark/pull/900).

**Phase 1: Actuation path classification and hit rates ([Completed](https://github.com/llm-d/llm-d-benchmark/pull/1429))**

The nop harness [classifies actuations and computes hit rates](https://github.com/llm-d/llm-d-benchmark/blob/8390501eca29829fc3da4927b14e1624b3df86cb/workload/harnesses/fma_functions.py#L1020).
It uses sleep/wake metrics to identify hot starts and compares the launcher and requester
pod creation timestamps to distinguish warm starts from cold starts with a new launcher.
For each iteration, the harness reports the fraction of classified actuations in each of
these three paths alongside the existing timing metrics.

**Phase 2: Per-path timing metrics**

Once actuation paths are classified, isolate the path-specific timing components:

- **T_wake** (hot): measure the `/wake_up` round-trip, approximated by the requester pod's
  transition from creation to Ready on known-hot actuations.
- **T_instance_create** (warm and cold start with launcher): time from the launcher receiving
  a create request to DPC relaying readiness. Initially approximated by (requester dual-label
  timestamp - launcher pod Ready timestamp), which is an upper bound that includes DPC
  reconciliation overhead. A tighter measurement requires DPC log parsing or Prometheus
  histograms (see alternative observability approaches above).
- **T_cold_launcher** (cold start with launcher): end-to-end from launcher pod creation
  timestamp to DPC relaying readiness to the requester pod.

**Phase 3: Multi-replica and scenario coverage**

The initial implementation in [llm-d-benchmark #900](https://github.com/llm-d/llm-d-benchmark/pull/900) scales 0->1->0 per iteration. This phase adds support for scaling
0->N to cover the "Fast Replica Scale Up" (1->N) scenario:

- Add `fma.replicas` config alongside the existing `fma.iterations`.
- Extend `benchmark_fma()` to scale to N replicas and collect per-pod actuation path
  classifications and timing.

**Phase 4: Configurable actuation paths via scenario YAML**

The initial FMA deployment template in [llm-d-benchmark #900](https://github.com/llm-d/llm-d-benchmark/pull/900) (`24_fma-deployment.yaml.j2`) hardcoded vLLM
options (`--enable-sleep-mode`, `--max-model-len`, `--gpu-memory-utilization`,
`--tensor-parallel-size`). The current [FMA deployment template](https://github.com/llm-d/llm-d-benchmark/blob/main/config/templates/jinja/24_fma-deployment.yaml.j2)
already reads `model.maxModelLen`, `model.gpuMemoryUtilization`, and
`fma.launcher.tensorParallelSize` from the scenario and still enables sleep mode.

The original plan called for the following changes.

- Templatize vLLM flags in the InferenceServerConfig spec from scenario YAML
  (analogous to how the standalone template uses `standalone.vllm.additionalFlags`).
- Add example scenario variants: `fma-hot.yaml` (sleep mode on, pre-populated launchers),
  `fma-warm.yaml` (sleeper limit 0 to force warm starts), standalone baseline for cold
  start comparison.
- Add FMA-specific DoE experiment YAML for treatment combinations: replica count, sleep
  mode on/off, sleeper limit, model variant.

**Phase 5: Reporting and visualization (optional)**

- Extend the nop analysis script to produce per-path timing breakdowns and hit rate
  (Hot_hit_rate, Warm_hit_rate) summaries.
- Consider Grafana dashboards for actuation latency over time.

Throughout all phases, the FMA benchmark lifecycle (deploy, measure, teardown) should
remain framework-agnostic and pluggable into benchmarking frameworks beyond llm-d-benchmark.


## Legacy Benchmark Tooling

See [benchmark_legacy.md](benchmark_legacy.md) for documentation on the original `benchmark_base.py` tool.
