# End-to-end test recipe

This is a recipe that a contributor can follow to do end-to-end
testing, using a container registry and a GPU-bearing Kubernetes
cluster that the contributor is authorized to use.

## Setup

Configure kubectl to work with the cluster of your choice.

Set the shell variable `CONTAINER_IMG_REG` to the registry that you
intend to use. For example, the following might work for you.

```shell
CONTAINER_IMG_REG=quay.io/${LOGNAME}/fma
```

Build and push the requester container image with a command like the
following. You can omit the `TARGETARCH` if the runtime ISA matches
your build time ISA.

```shell
make build-requester CONTAINER_IMG_REG=$CONTAINER_IMG_REG TARGETARCH=amd64
make push-requester  CONTAINER_IMG_REG=$CONTAINER_IMG_REG
```

Build the dual-pods controller image. Omit TARGETARCH if not
cross-compiling. NOTE: you will need a local Go development
environment, including [ko](https://ko.build/).

```shell
make build-controller CONTAINER_IMG_REG=$CONTAINER_IMG_REG
```

For example, it will looks something like the following.

```console
user@machine llm-d-fast-model-actuation % make build-controller CONTAINER_IMG_REG=$CONTAINER_IMG_REG
KO_DOCKER_REPO=quay.io/user/fma ko build -B ./cmd/dual-pods-controller -t 88ce25e --platform all
...
2025/10/30 15:58:05 Published quay.io/user/fma/dual-pods-controller:88ce25e@sha256:0fdc3415247e47e742305738b50777ad78a8b8ceb502977b1e6ab3e8bee3c52a
quay.io/user/fma/dual-pods-controller:88ce25e@sha256:0fdc3415247e47e742305738b50777ad78a8b8ceb502977b1e6ab3e8bee3c52a

```

In preparation for usage of the controller image that you just built, define a
shell variable to hold the tag of the image container just built (you
can see that tag in the last line of the output). Continuing the above
example, that would go as follows.

```shell
IMAGE_TAG=88ce25e # JUST AN EXAMPLE - USE WHAT YOU BUILT
```

Build and push the launcher image.

```shell
make build-and-push-launcher CONTAINER_IMG_REG=$CONTAINER_IMG_REG LAUNCHER_IMG_TAG=latest
```

If your cluster supports `ValidatingAdmissionPolicy` objects (which
became generally available in Kubernetes release 1.30) and you are
authorized to create them then create the ones for protecting FMA
objects with the following command. Otherwise, don't worry; these
objects are not required for correct controller functioning, they are
only for rejecting improper object updates. [Example
7](#example-7-exercise-protection-against-unwanted-label-and-annotation-modifications)
demonstrates some such rejections.

```shell
kubectl apply -f config/validating-admission-policies.yaml
```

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
[cluster-sharing rules](cluster-sharing.md#solution-for-the-customresourcedefinition-objects)
rather than overwriting existing definitions. If compatible CRDs are
already installed, skip the apply command but still wait for establishment
before continuing.

Instantiate the Helm chart for the FMA controllers. This deploys both
the dual-pods controller and the launcher-populator by
default. Specify the tag produced by the build above. Specify the name
of the ClusterRole to use for Node get/list/watch authorization, or
omit if not needed. To deploy without the launcher-populator, add
`--set launcherPopulator.enabled=false`.

NOTE: if you have done this before then you will need to delete the
old Helm chart instance before re-making it.

```shell
helm upgrade --install fma charts/fma-controllers \
  --set global.imageRegistry="${CONTAINER_IMG_REG}" \
  --set global.imageTag="${IMAGE_TAG}" \
  --set global.nodeViewClusterRole=vcp-node-viewer
```

Create a ServiceAccount for the launcher Pods. The launcher Pod's
`state-change-reflector` sidecar (added by the dual-pods controller)
reads and patches its own Pod.

```shell
kubectl create sa e2e-launcher
kubectl create role e2e-launcher --verb=get,patch --resource=pods
kubectl create rolebinding e2e-launcher --role=e2e-launcher --serviceaccount="$(kubectl get sa default -o jsonpath='{.metadata.namespace}')":e2e-launcher
```

Create a `LauncherConfig` and an `InferenceServerConfig` for the
server-requesting Pods to use. See [the dual-pods design
document](dual-pods.md#launcher-based-pods) for more about these
objects.

```shell
kubectl apply -f - <<EOF
apiVersion: fma.llm-d.ai/v1alpha1
kind: LauncherConfig
metadata:
  name: e2e-launcher-config
spec:
  maxInstances: 2
  inferencePorts:
  - 8005
  - 8006
  podTemplate:
    spec:
      serviceAccountName: e2e-launcher
      containers:
        - name: inference-server
          image: ${CONTAINER_IMG_REG}/launcher:latest
          imagePullPolicy: Always
          command:
          - /app/launcher.py
          - --log-level=info
          env:
          - name: HF_HOME
            value: /tmp
          - name: VLLM_CACHE_ROOT
            value: /tmp
          - name: FLASHINFER_WORKSPACE_BASE
            value: /tmp
          - name: TRITON_CACHE_DIR
            value: /tmp
          - name: XDG_CACHE_HOME
            value: /tmp
          - name: XDG_CONFIG_HOME
            value: /tmp
          resources:
            limits:
              memory: 20Gi
---
apiVersion: fma.llm-d.ai/v1alpha1
kind: InferenceServerConfig
metadata:
  name: e2e-isc
spec:
  modelServerConfig:
    options: >-
      --model ibm-granite/granite-3.3-2b-instruct
      --enable-sleep-mode
      --max-model-len=32768
      --gpu-memory-utilization=0.8
    env_vars:
      VLLM_SERVER_DEV_MODE: "1"
    labels:
      model-reg: ibm-granite
      model-repo: granite-3.3-2b-instruct
  launcherConfigName: e2e-launcher-config
EOF
```

Following are some things to keep in mind about these definitions.

- Make sure that the (main, not GPU) memory limit of the launcher is
  big enough to contain the off-loaded model tensors of the sleeping
  vLLM instances (see [Main memory
  planning](dual-pods.md#main-memory-planning)).

- Limit the GPU memory utilization to leave enough room for the
  maximum number of sleeping vLLM instances that you plan to have on
  any given GPU, including instances in other launchers.
  `maxInstances` limits instances per launcher, not per GPU (see [GPU
  memory planning](dual-pods.md#gpu-memory-planning)).

- You may need to add a `vllm serve` argument for `--kv-cache-memory`.
  I do not understand why the default gets into trouble, but I see it
  doing that. Look in the startup log from vllm for a statement like
  the following (showing that it is using too much memory for kv
  cache): "Free memory on device (43.9/44.39 GiB) on startup. Desired
  GPU memory utilization is (0.8, 35.51 GiB). Actual usage is 4.74 GiB
  for weight, 0.23 GiB for peak activation, 0.02 GiB for non-torch
  memory, and 0.62 GiB for CUDAGraph memory. Replace
  gpu_memory_utilization config with `--kv-cache-memory=31966072012`
  to fit into requested memory, or `--kv-cache-memory=40974729216` to
  fully utilize gpu memory. Current kv cache memory in use is
  32786058444 bytes".

Finally, define a shell function that creates a new ReplicaSet whose
members will not match members of other invocations of this same shell
function.

```shell
function mkrs() {
local instance
instance="$(date +%Y%m%d-%H%M%S)-${RANDOM}"
kubectl apply -f - <<EOF
apiVersion: apps/v1
kind: ReplicaSet
metadata:
  name: my-request-${instance}
  labels:
    app: dp-example
spec:
  replicas: 1
  selector:
    matchLabels:
      app: dp-example
      instance: "${instance}"
  template:
    metadata:
      labels:
        app: dp-example
        instance: "${instance}"
      annotations:
        dual-pods.llm-d.ai/admin-port: "8081"
        dual-pods.llm-d.ai/inference-server-config: e2e-isc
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
}
```


## Example 1: cycle server-requesting Pod

Create a ReplicaSet of 1 server-requesting Pod.

```shell
mkrs
```

### Expect a bound launcher Pod

Expect that soon after the requester in the server-requesting Pod
starts running (NOTE: this is BEFORE the Pod is marked as "ready"),
the dual-pods controller will bind it to a launcher Pod on the same
Node, creating that launcher Pod if no suitable one exists. A launcher
Pod's name starts with `launcher-` followed by the name of its
`LauncherConfig`. The controller then has that launcher create (or
wake) a vLLM instance using the GPUs assigned to the
server-requesting Pod.

Expect that once the dual-pods controller starts working on a
server-requesting Pod, the Pod will have an annotation with name
`dual-pods.llm-d.ai/status` and a value reflecting the current status
for that Pod, using [the defined data
structure](../pkg/api/interface.go) (see ServerRequestingPodStatus).

Expect that eventually the vLLM instance is awake and serving, and
soon after that the server-requesting Pod is marked as ready. The
launcher's log shows it creating the vLLM instance; the instance's
stdout/stderr is captured separately.

To fetch the instance's startup log, set `REQUESTER_POD_NAME` to the
name of the server-requesting Pod created by your ReplicaSet, then
find its launcher and instance ID:

```shell
LAUNCHER_POD_NAME=$(kubectl get pod "$REQUESTER_POD_NAME" -o jsonpath='{.metadata.labels.dual-pods\.llm-d\.ai/dual}')
INSTANCE_ID=$(kubectl get pod "$LAUNCHER_POD_NAME" -o jsonpath='{.metadata.annotations.dual-pods\.llm-d\.ai/instance-id}')
```

In another terminal, forward the launcher's API port, replacing
`LAUNCHER_POD_NAME` below with the name obtained above. Leave this
command running while fetching the log.

```shell
kubectl port-forward pod/LAUNCHER_POD_NAME 8001:8001
```

Once port forwarding is ready, run the following in the original
terminal:

```shell
curl --fail --show-error "http://localhost:8001/v2/vllm/instances/${INSTANCE_ID}/log"
```

This returns up to the first 1 MiB of the log. For longer logs, use the
[instance log API's byte ranges](launcher.md#get-instance-logs). Stop
port forwarding with Ctrl-C when finished.

FYI, the following commands produce Pod listings that show FYI
information tacked on by the dual-pods controller.

```shell
kubectl get pods -o 'custom-columns=NAME:.metadata.name,PHASE:.status.phase,COND2:.status.conditions[2].type,VAL2:.status.conditions[2].status,DUAL:.metadata.labels.dual-pods\.llm-d\.ai/dual,GPUS:.metadata.annotations.dual-pods\.llm-d\.ai/accelerators,SLEEPING:.metadata.labels.dual-pods\.llm-d\.ai/sleeping'


kubectl get pods -L dual-pods.llm-d.ai/dual,dual-pods.llm-d.ai/sleeping,dual-pods.llm-d.ai/instance
```

The following command will query Prometheus metrics from the nvidia
infrastructure in an OpenShift cluster to produce a listing that shows
a little information about each GPU. But beware, experience shows that
the "Assoc" field is flaky, even without the subterfuge of the
dual-pods controller in action. This requires you to set a shell
variable named `cluster_domain` to the domain used for external access
to applications in your cluster (i.e., where the Ingress/Route
listener is listening).

```shell
curl -sSkG \
  -H "Authorization: Bearer $(oc whoami -t)" \
  --data-urlencode query=DCGM_FI_DEV_FB_USED \
  https://prometheus-k8s-openshift-monitoring.apps.$cluster_domain/api/v1/query \
  | jq -c '.data.result[] | {Hostname: .metric.Hostname, GPU: .metric.gpu, ID: .metric.UUID, Assoc: .metric.exported_namespace!=null, Mem: .value[1]}' | sort
```

### Delete server-requesting Pod

Use `kubectl scale --replicas=0` to scale the ReplicaSet down to 0
replicas. Expect that the server-requesting Pod gets deleted, and
that its vLLM instance is put to sleep while the launcher Pod remains.

## Example 2: reflect launcher Pod deletion

Start like example 1, but finish by deleting the bound launcher Pod
instead of the server-requesting one. Expect that the launcher and
server-requesting Pods both go away, and then a replacement
server-requesting Pod should appear and get satisfied as in example 1.

## Example 3: deletions while controller is not running

Modify the first two examples by surrounding the pod deletion by first
`helm delete fma` to remove the controller and then, after the Pod
deletion, re-instantiate the controller Helm chart. Remember when
using `kubectl delete` that it will hang until the controller is
re-instantiated to remove the controller's finalizer on the Pod,
unless you use `kubectl delete --wait=false`. The right stuff should
finish happening after the second controller starts up.

## Example 4: Node cordon

Setup and create the ReplicaSet. Then `kubectl cordon` the node where
the dual pods are. Observe that nothing changes. Prod the system,
e.g., by adding unimportant annotations to the pods. Observe that
still nothing happens.

If you are fast, try doing `kubectl cordon` between (a) the time when
the server-requesting Pod gets scheduled and (b) the time when it gets
bound to a launcher Pod. If you can do that, observe that the
dual-pods controller deletes the server-requesting Pod.

## Example 5: Node deletion

Setup and create the dual pods. Then delete the Node that they are
running on. Observe that eventually both Pods go away.

## Example 6: Sleep and wake

Whenever using sleep and wake, you have responsibility for not
overloading the GPU memory. Plan a division of GPU memory between
awake inference servers and sleeping ones. Thus far, we find that a
sleeping one takes between 1 and 2 GiB of GPU memory. Using 2 GiB as
an estimate, reserve `S * 2 GiB` on each GPU, where `S` is the maximum
number of sleeping instances you plan to have on that GPU across all
launchers. Measure the sleeping-instance memory for your workload to
check that estimate (see [GPU memory
planning](dual-pods.md#gpu-memory-planning)).

`LauncherConfig.spec.maxInstances` limits one launcher, not one GPU.
The `(maxInstances - 1) * 2 GiB` estimate accounts only for sleepers in
a launcher with one awake instance. Other launchers sharing the GPU
can also hold sleepers; a launcher with no awake instance can hold up
to `maxInstances` of them. The per-launcher limit does not enforce the
planned GPU-wide sleeping-instance count `S`.

Testing wake-up is a little challenging when there are many GPUs
available, because the likelihood of re-use is low. You can
artificially improve your odds by pinning the server-requesting Pod to
a node with few GPUs. For example, I did this by adding the following
to the PodSpec in the ReplicaSet; I was using a cluster that had only
one un-allocated GPU of that type.

```yaml
      nodeSelector: { "nvidia.com/gpu.product": "NVIDIA-L40S" }
```

Follow example 1, up through getting the server-requesting Pod ready.

Next, scale the ReplicaSet down to zero replicas.

```shell
kubectl scale rs/my-request --replicas=0
```

Expect that the server-requesting Pod goes away and the launcher Pod
continues to exist, with no finalizer and with its
`dual-pods.llm-d.ai/sleeping` label set to `"true"`. Expect that if
you HTTP GET the `/is_sleeping` path of the vLLM instance (at the
launcher Pod's IP and the instance's port from the `LauncherConfig`'s
`inferencePorts`), the response says that it is indeed sleeping.
Examine the dual-pods controller's log.

```shell
kubectl logs deploy/fma-dual-pods-controller > /tmp/fma-dpctlr.log
```

Expect to find a message "Unbound server-providing Pod", and later a
message "End of life of inference server".

Next, scale the ReplicaSet back up to 1 replica. Expect to find a new
server-requesting Pod, with a different name than before. Get the
latest controller log. Now the question is, did the new
server-requesting Pod get assigned the same GPU as the original?  Look
for log message "Found GPUs", and look at the value of "gpuUUIDs". If
it is NOT the same in the two log messages, the two server-requesting
Pods did NOT get the same GPU assigned. Try again.

If the two server-requesting Pods got the same GPU assigned, expect the
existing launcher Pod to be bound again and its sleeping vLLM instance
to be woken up and used. Look for the log messages "Bound
server-providing Pod" and "Woke inference server", and expect that no
new launcher Pod or vLLM instance is created. Expect a new
"Successfully relayed the readiness" log message in the dual-pods
controller log.

## Example 7: Exercise protection against unwanted label and annotation modifications

Kubernetes `ValidatingAdmissionPolicy` (using CEL) objects are used to
protect a subset of annotations and labels that are critical to FMA
controller operations (dual-pods controller and
launcher-populator).

Ensure the Helm chart has installed the policy objects:

```shell
kubectl get validatingadmissionpolicy fma-immutable-fields fma-bound-serverreqpod
```

Create examples of an inference server config and a launcher config:

```shell
kubectl apply -f - <<EOF
apiVersion: fma.llm-d.ai/v1alpha1
kind: InferenceServerConfig
metadata:
  name: my-is-config
spec:
  modelServerConfig:
    options: "--model TinyLlama/TinyLlama-1.1B-Chat-v1.0 --enable-sleep-mode"
    env_vars:
      VLLM_SERVER_DEV_MODE: "1"
      VLLM_LOGGING_LEVEL: "DEBUG"
    labels:
      example.fma.llm-d.ai/isc-label: example-value
    annotations:
      example.fma.llm-d.ai/isc-annotation: example-value
  launcherConfigName: my-launcher-config
---
apiVersion: fma.llm-d.ai/v1alpha1
kind: LauncherConfig
metadata:
  name: my-launcher-config
spec:
  maxInstances: 4
  inferencePorts:
  - 8005
  - 8006
  - 8007
  - 8008
  podTemplate:
    spec:
      containers:
        - name: inference-server
          image: ${CONTAINER_IMG_REG}/launcher:latest
          imagePullPolicy: IfNotPresent
          command:
          - /bin/bash
          - "-c"
          args:
          - |
            uvicorn launcher:app \
            --host 0.0.0.0 \
            --log-level info \
            --port 8001
EOF
```

Create a ReplicaSet of server-requesting Pods

```shell
kubectl apply -f - <<EOF
apiVersion: apps/v1
kind: ReplicaSet
metadata:
  name: my-requester-example
  labels:
    app: validation-example
spec:
  replicas: 1
  selector:
    matchLabels:
      app: validation-example
  template:
    metadata:
      labels:
        app: validation-example
      annotations:
        dual-pods.llm-d.ai/admin-port: "8081"
        dual-pods.llm-d.ai/inference-server-config: my-is-config
    spec:
      containers:
        - name: inference-server
          image: ${CONTAINER_IMG_REG}/requester:latest
          imagePullPolicy: IfNotPresent
          command:
          - /app/requester
          ports:
          - name: probes
            containerPort: 8080
          - name: spi
            containerPort: 8081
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

```shell
# Wait for requester pod to be created
kubectl wait --for=jsonpath='{.items[0].metadata.name}' pods -l app=validation-example --timeout=60s

# Get the requester pod name
REQUESTER_POD_NAME=$(kubectl get pods -l app=validation-example -o jsonpath='{.items[0].metadata.name}')

# Wait for launcher pod to be created
kubectl wait --for=jsonpath='{.items[0].metadata.name}' pods -l dual-pods.llm-d.ai/launcher-config-name=my-launcher-config --timeout=60s

# Get the launcher pod name
LAUNCHER_POD_NAME=$(kubectl get pods -l dual-pods.llm-d.ai/launcher-config-name=my-launcher-config -o jsonpath='{.items[0].metadata.name}')
```

Wait for the dual-pods controller to establish binding:

```shell
kubectl wait --for=jsonpath="{.metadata.labels.dual-pods\.llm-d\.ai/dual}"="${LAUNCHER_POD_NAME}" pod/${REQUESTER_POD_NAME} --timeout=60s
```

Now verify that protected annotations and labels cannot be modified:

```shell
# This should fail - attempting to change immutable annotation on launcher
kubectl annotate pod ${LAUNCHER_POD_NAME} "dual-pods.llm-d.ai/requester=patched" --overwrite

# This should fail - attempting to change immutable label on launcher
kubectl label pod ${LAUNCHER_POD_NAME} "dual-pods.llm-d.ai/dual=patched-pod" --overwrite

# This should fail - attempting to change immutable annotation on bound requester
kubectl annotate pod ${REQUESTER_POD_NAME} "dual-pods.llm-d.ai/inference-server-config=patched-config" --overwrite

# This should succeed - changing non-protected label on bound requester
kubectl label pod ${REQUESTER_POD_NAME} "regular-label=yes" --overwrite
```
