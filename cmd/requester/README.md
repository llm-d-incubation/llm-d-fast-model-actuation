This document describes the requester and shows how to exercise it with the
dual-pods controller and a launcher in a GPU-bearing Kubernetes cluster,
using model `ibm-granite/granite-3.3-2b-instruct`.

## Requester Overview

The requester executable runs in the requester container of a server-requesting
Pod. Its purpose is two-fold:

1. **Look to the rest of llm-d like an inference server.** The requester listens
   on the same set of ports an inference server would and can forward client
   traffic to the bound vLLM instance via a built-in TCP reverse proxy.
2. **Relay controller-bound state to and from the dual-pods controller.** The
   requester exposes a small SPI surface so that the dual-pods controller can
   read GPU IDs, push the bound server's address, and update readiness state.

The reverse TCP proxy can make the requester look *more* like an inference
server than it otherwise would: client requests can be sent directly to the
requester Pod's IP and the proxy forwards them to the actual server-providing
Pod after binding.

The server-requesting Pod runs three servers:

| Server | Default Port | Purpose |
|--------|-------------|---------|
| Probes | 8080 | Readiness relay (`/ready` endpoint) — reflects the health status of the bound inference server |
| SPI | 8081 | Dual-pods controller interface — exposes GPU info, accepts proxy configuration at `/v1/proxy/config`, and relays readiness through `/v1/become-ready` and `/v1/become-unready` |
| Proxy | 8082 | TCP reverse proxy listen port — accepts client connections and forwards them to the bound vLLM instance; has no listener at all until configured |

### TCP Proxy

The requester carries a **TCP proxy** that can forward traffic to the bound
inference server. After binding, once the provider has a Pod IP, the dual-pods
controller PUTs its address to the SPI endpoint at `/v1/proxy/config`. The
proxy then starts listening on its `--proxy-port`; the PUT succeeds only after
the listener starts. Control clients can query the current configuration with
`GET /v1/proxy/config`.

Using the proxy remains optional for clients: they can send traffic to the
requester Pod's proxy port, or continue to reach the inference server through
another data path.

## Command-line flags

Besides the klog flags, which `--help` lists:

| Flag | Default | Description |
|------|---------|-------------|
| `--probes-port` | `8080` | Port number for readiness/liveness probes |
| `--spi-port` | `8081` | Port for dual-pods SPI requests |
| `--proxy-port` | `8082` | TCP proxy listen port for forwarding client connections |
| `--proxy-dial-timeout` | `10s` | Timeout for dialing the backend inference server |

## Local Testing

Build and push the requester container image (use your favorite
`CONTAINER_IMG_REG`) with a command like the following. You can omit
the `TARGETARCH` if the runtime ISA matches your build time ISA.

```shell
make build-requester CONTAINER_IMG_REG=$CONTAINER_IMG_REG TARGETARCH=amd64
make push-requester  CONTAINER_IMG_REG=$CONTAINER_IMG_REG
```

Build the dual-pods controller image.

```shell
make build-controller CONTAINER_IMG_REG=$CONTAINER_IMG_REG
```

Build and push the launcher image for an amd64 cluster. The
`build-launcher` target builds only for `linux/amd64`; for an arm64
cluster, use the multi-platform command in the note below.

```shell
make build-launcher push-launcher CONTAINER_IMG_REG=$CONTAINER_IMG_REG LAUNCHER_IMG_TAG=latest
```

**NOTE**: The instructions here are about local testing. To build and
  publish images for others to use the following commands, with
  judicious choices for the shell variables therein.

```shell
make build-and-push-requester CONTAINER_IMG_REG=$CONTAINER_IMG_REG REQUESTER_IMG_TAG=$YOUR_DESIRED_TAG

make build-and-push-launcher CONTAINER_IMG_REG=$CONTAINER_IMG_REG LAUNCHER_IMG_TAG=$YOUR_DESIRED_TAG

make build-controller CONTAINER_IMG_REG=$CONTAINER_IMG_REG IMAGE_TAG=$YOUR_DESIRED_TAG
```

**END OF NOTE**

Before deploying the controllers, install the FMA custom resource
definitions (CRDs) and wait for them to become established. The Helm
chart does not install them. On a fresh cluster, run the following
from the repository root with authorization to manage CRDs, or ask a
cluster administrator to do so:

```shell
kubectl apply --server-side -f config/crds.yaml
kubectl wait --for=condition=Established --timeout=60s -f config/crds.yaml
```

On a shared cluster, coordinate CRD changes according to the
[cluster-sharing rules](../../docs/cluster-sharing.md#solution-for-the-customresourcedefinition-objects)
rather than overwriting existing definitions. If compatible CRDs are
already installed, skip the apply command but still wait for establishment
before continuing.

Instantiate the Helm chart for the FMA controllers. This deploys both the dual-pods controller and the launcher-populator by default. Specify the tag produced by the build above. Specify the name of the ClusterRole to use for Node get/list/watch authorization, or omit if not needed.

```shell
helm upgrade --install fma charts/fma-controllers \
  --set global.imageRegistry="${CONTAINER_IMG_REG}" \
  --set global.imageTag="9010ece" \
  --set global.nodeViewClusterRole=vcp-node-viewer
```

To deploy only the dual-pods controller (without the launcher-populator):

```shell
helm upgrade --install fma charts/fma-controllers \
  --set global.imageRegistry="${CONTAINER_IMG_REG}" \
  --set global.imageTag="9010ece" \
  --set global.nodeViewClusterRole=vcp-node-viewer \
  --set launcherPopulator.enabled=false
```

Create a ServiceAccount for the launcher Pods. The launcher Pod's
`state-change-reflector` sidecar (added by the dual-pods controller) reads and
patches its own Pod.

```shell
kubectl create sa example-launcher
kubectl create role example-launcher --verb=get,patch --resource=pods
kubectl create rolebinding example-launcher --role=example-launcher --serviceaccount="$(kubectl get sa default -o jsonpath='{.metadata.namespace}')":example-launcher
```

Create a `LauncherConfig` and an `InferenceServerConfig` (see [the dual-pods
design](../../docs/dual-pods.md#launcher-based-pods) for the meaning of these
settings).

```shell
kubectl apply -f - <<EOF
apiVersion: fma.llm-d.ai/v1alpha1
kind: LauncherConfig
metadata:
  name: my-launcher-config
spec:
  maxInstances: 2
  inferencePorts:
  - 8005
  - 8006
  podTemplate:
    spec:
      serviceAccountName: example-launcher
      containers:
        - name: inference-server
          image: ${CONTAINER_IMG_REG}/launcher:latest
          imagePullPolicy: Always
          command:
          - /app/launcher.py
          - --log-level=info
          env:
          - name: HF_HOME
            value: "/tmp"
          - name: VLLM_CACHE_ROOT
            value: "/tmp"
          - name: FLASHINFER_WORKSPACE_BASE
            value: "/tmp"
          - name: TRITON_CACHE_DIR
            value: "/tmp"
          - name: XDG_CACHE_HOME
            value: "/tmp"
          - name: XDG_CONFIG_HOME
            value: "/tmp"
---
apiVersion: fma.llm-d.ai/v1alpha1
kind: InferenceServerConfig
metadata:
  name: my-is-config
spec:
  modelServerConfig:
    options: >-
      --model ibm-granite/granite-3.3-2b-instruct
      --enable-sleep-mode
      --max-model-len=32768
    env_vars:
      VLLM_SERVER_DEV_MODE: "1"
    labels:
      model-reg: ibm-granite
      model-repo: granite-3.3-2b-instruct
  launcherConfigName: my-launcher-config
EOF
```

Create a ReplicaSet of 1 server-requesting Pod.

```shell
kubectl apply -f - <<EOF
apiVersion: apps/v1
kind: ReplicaSet
metadata:
  name: my-request
spec:
  replicas: 1
  selector:
    matchLabels:
      app: dp-example
  template:
    metadata:
      labels:
        app: dp-example
      annotations:
        dual-pods.llm-d.ai/admin-port: "8081"
        dual-pods.llm-d.ai/inference-server-config: my-is-config
    spec:
      containers:
        - name: inference-server
          image: ${CONTAINER_IMG_REG}/requester:latest
          imagePullPolicy: Always
          ports:
          - name: probes
            containerPort: 8080
          - name: spi
            containerPort: 8081
          - name: proxy
            containerPort: 8082
          readinessProbe:
            httpGet:
              path: /ready
              port: 8080
            initialDelaySeconds: 2
            periodSeconds: 5
          resources:
            limits:
              nvidia.com/gpu: "1"
              cpu: "200m"
              memory: 250Mi
EOF
```

Check the allocated GPU, by asking the requester's SPI server.

```shell
REQ_POD=$(kubectl get pods -l app=dp-example -o jsonpath='{.items[0].metadata.name}')
REQ_IP=$(kubectl get pod $REQ_POD -o jsonpath='{.status.podIP}')
curl $REQ_IP:8081/v1/dual-pods/accelerators
```

Expect a JSON list of GPU UUIDs, such as
`["GPU-0d1d8df2-4bc7-98fe-1d41-a5d13a5866d1"]`.

Check the launcher Pod that the dual-pods controller bound to the
server-requesting Pod. The `dual-pods.llm-d.ai/dual` label on each Pod names
the other, and the `dual-pods.llm-d.ai/instance` label on the
server-requesting Pod identifies the vLLM instance in the launcher.

```shell
kubectl get pods -L dual-pods.llm-d.ai/dual,dual-pods.llm-d.ai/sleeping,dual-pods.llm-d.ai/instance
LAUNCHER_POD=$(kubectl get pod $REQ_POD -o jsonpath='{.metadata.labels.dual-pods\.llm-d\.ai/dual}')
kubectl get pod $LAUNCHER_POD -o yaml | yq .metadata
```

Check the relayed readiness. Once the vLLM instance is awake, the dual-pods
controller relays readiness to the requester.

```shell
kubectl wait pod/$REQ_POD --for=condition=Ready --timeout=600s
curl $REQ_IP:8080/ready
```

Make an inference request.

### Via the TCP proxy

Once the bound provider had a Pod IP, the dual-pods controller configured the
proxy, so an inference request to the server-requesting Pod reaches the model.
The proxy forwards the TCP connection without interpreting the API request.
The proxy's configuration shows the launcher Pod's IP and the port, from the
`LauncherConfig`'s `inferencePorts`, that the vLLM instance listens on.

```shell
curl -s http://$REQ_IP:8081/v1/proxy/config
curl -s http://$REQ_IP:8082/v1/completions \
  -H "Content-Type: application/json" \
  -d '{
    "model": "ibm-granite/granite-3.3-2b-instruct",
    "prompt": "The capital of France is",
    "max_tokens": 30
  }'
```

### Direct to inference server

The same request can go straight to the vLLM instance in the launcher Pod,
using the address and port shown by the proxy configuration above.

```shell
curl -s http://<address>:<port>/v1/completions \
  -H "Content-Type: application/json" \
  -d '{
    "model": "ibm-granite/granite-3.3-2b-instruct",
    "prompt": "The capital of France is",
    "max_tokens": 30
  }'
```

Check the log of the server-requesting pod.

```shell
kubectl logs $REQ_POD
```

Clean up. Deleting the server-requesting Pod puts its vLLM instance to sleep;
the launcher Pod remains, for reuse, until its `LauncherConfig` is deleted.

```console
$ kubectl delete rs my-request
$ kubectl delete inferenceserverconfig my-is-config
$ kubectl delete launcherconfig my-launcher-config
$ helm delete fma
```
