# FMA requester-proxy overhead — point-in-time snapshot

> **This is a one-time measurement snapshot, not a maintained document.**
> It captures a single A/B run from **2026-11-20** against launcher **v0.8.0**
> (model Qwen/Qwen3-8B, `nop` harness). It is **not** intended to be re-run or
> updated for future releases; treat the numbers as representative of that point in
> time only. Later releases may change actuation behavior and invalidate these values.

**Question:** what actuation-latency overhead does the v0.8.0 requester TCP proxy add,
across actuation paths?

## Timing-source note

Each actuation iteration records a `timing_source`:
- `dpc` — the tight, controller-derived anchor (dual-pods controller timestamps).
  Preferred; most accurate.
- `kube_container_start` — a looser fallback derived from Kubernetes container
  start times. Should be flagged, not averaged with `dpc` values.

## Arms

- Arm A (v0.8.0, proxy path): unmodified v0.8.0, New API. EPP routes through the
  requester TCP proxy. Harness measures the proxy endpoint.
- Arm B (v0.8.0, direct read): same v0.8.0 binary, harness forced to read the
  inference-server port (`LLMDBENCH_FMA_SKIP_PROXY_LOOKUP=1`). This changed only what
  the harness MEASURED; the proxy stayed deployed and in the datapath. NOT a true
  no-proxy run.
- Arm C (v0.7.1, no proxy): pre-proxy FMA. Genuine proxy-free datapath, but confounds
  proxy removal with the whole v0.7.1->v0.8.0 delta.
- Arm D (v0.8.0, Old API, no proxy): same v0.8.0 binary, objects migrated to the Old
  API (the inference-server config carries `modelServerConfig.port` + EPP labels; EPP
  labels dropped from the requester). EPP routes straight to the launcher, bypassing
  the proxy. The clean same-binary no-proxy comparison. Endpoints confirmed direct to
  the launcher pool ports (not the requester proxy), no proxy in the datapath.

## Results

Stats are over dpc-source iterations only; sd reported where n > 1. All values in
seconds.

Hot path `t_wake` (s):
| Arm | n (dpc) | mean | median | min-max | sd |
|---|---|---|---|---|---|
| A (proxy) | 8 | 0.443 | 0.441 | 0.436-0.451 | 0.006 |
| B (direct read) | 2 | 0.437 | 0.437 | 0.426-0.449 | 0.016 |
| C (v0.7.1 no-proxy) | 1 | 0.426 | 0.426 | 0.426-0.426 | n/a |
| D (v0.8.0 Old API, no-proxy) | 5 | 0.433 | 0.434 | 0.429-0.438 | 0.004 |

Warm path `t_instance_create` (s):
| Arm | n (dpc) | mean | median | min-max | sd |
|---|---|---|---|---|---|
| A (proxy) | 2 | 58.66 | 58.66 | 55.46-61.86 | 4.53 |
| C (v0.7.1 no-proxy) | 9 | 54.83 | 56.79 | 52.07-57.10 | 2.61 |
| D (v0.8.0 Old API, no-proxy) | 4 | 57.40 | 56.31 | 50.79-66.20 | 7.41 |

Hot path: mean and median agree to within 0.001s per arm, so the hot distribution is
tight and symmetric. Warm path: Arm C's mean (54.83) sits below its median (56.79)
because its 9 dpc iterations are bimodal -- clustered near ~52s and ~57s with nothing
between -- so the mean falls in the empty gap while the median lands on real data.
Read C's warm central value as the median. The mean/median split does not change the
cross-arm picture: by either statistic the A-vs-D gap (<=2.4s) stays far inside the
within-arm spread.

Arm B warm is excluded from the table (only 3 of 8 iterations landed on dpc; the rest
on kube_container_start). For transparency, its 3 dpc values are 55.61, 57.03, 65.24
(mean 59.29, min-max 55.61-65.24, sd 5.20) -- still not a usable warm point given the
mixed timing source.

Mixes (stochastic): A = 8/2, B = 2/8, C = 1/9, D = 5/5 (hot/warm).
Sources: A = 10 dpc; B = 5 dpc/5 kube; C = 10 dpc; D = 9 dpc/1 kube.

## Findings

- By "within-arm spread vs arm-to-arm difference": arm-to-arm difference is the gap
  between the arms' means (the proxy signal we are looking for); within-arm spread is
  how much iterations vary inside a single arm where nothing changed (the noise). When
  the spread equals or exceeds the difference, the signal is not separable from noise.
  This is an eyeball range-vs-range comparison, not a formal significance test (n is
  too small for one).
- **Hot path: no measurable proxy overhead** — arm means span 0.426-0.443s, every
  dpc sample falls in 0.426-0.451s, and within-arm sd is <=0.016s. The arm-to-arm
  difference (~0.017s) is the same size as the within-arm spread (Arm A alone ranges
  0.016s).
- **Warm path: no distinguishable proxy effect.** Cleanest comparison is Arm A
  (proxy) vs Arm D (no-proxy, same v0.8.0 binary): warm ranges overlap (A: 55.46-61.86,
  sd 4.53; D: 50.79-66.20, sd 7.41). Here the within-arm spread clearly exceeds the
  arm-to-arm difference -- the A-vs-D gap in means is ~1.3s while Arm D alone ranges
  15.4s -- so no proxy effect is separable from the noise at these sample sizes. Arm C
  (v0.7.1) agrees (52.07-57.10, sd 2.61). NOTE: the source of the within-run warm
  variance is NOT identified here -- iterations on the same launcher node with the same
  launcher creation timestamp still varied by ~10s, so it is not attributable to
  launcher startup or node differences from this data.
- Net: the v0.8.0 TCP proxy adds no detectable actuation-latency overhead on either
  path. Supports keeping the proxy (New API) as default.

## Method notes

- Proxy-vs-no-proxy is object-controlled in 0.8.0 (per FMA `dual-pods.md`): New API =
  port in `LauncherConfig.spec.inferencePorts`, traffic through the proxy; Old API
  (DEPRECATED) = port + EPP labels in `InferenceServerConfig.spec.modelServerConfig`,
  traffic bypassing the proxy. The llm-d-benchmark templates render the New API by
  default; Arm D opts into the Old API via a throwaway template gate.
- Arm D is the correct same-binary no-proxy measurement. Arm B only changed the
  harness's measurement target, not the routing, so it is not a valid no-proxy point
  (kept here for transparency).
- Single run per arm; stochastic actuation mix differed across arms. A firmer warm
  number would come from repeating Arm A and Arm D for more clean dpc samples.
