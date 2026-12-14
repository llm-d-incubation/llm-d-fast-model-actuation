#!/usr/bin/env bash

# Usage: $0 [--local | --release $semver]
# Current working directory must be the root of the Git repository.
#
# This script creates a `kind` cluster and uses it to test
# launcher-based server-providing pods independently.
#
# Required tools: kubectl, helm, curl, jq, yq (https://github.com/mikefarah/yq),
# kind (defaulting to Kubernetes 1.30 or higher).
#
# Optional: prometheus (to view Prometheus snapshot)

# This script installs the Prometheus Operator in the `kind` cluster.

# The last thing this script does is take a Prometheus TSDB snapshot.
# The snapshot is stored at "snaps/snap".
# The directory "snaps" is created if it does not already exist.

# To view that snapshot with your own Prometheus server, execute the following
# two commands and then browse http://localhost:9090/
# touch prom-config.yaml
# prometheus --config.file=prom-config.yaml --storage.tsdb.retention.time=1y --storage.tsdb.path=snaps/snap

set -euo pipefail

set -x

release=""

function usage() {
    (
        (( $# > 0 )) && echo "$*" || true
        cat <<EOF
$0 usage: OPTIONS

where OPTIONS are any of the following.

    --release[=]\$semver
    --local
EOF
    ) >& 2
}

while (( $# > 0 )); do
    case "$1" in
        (--release=*)
            release=${1#--release=};;
        (--release) if (( $# > 1 ))
                    then release="$2"; shift
                    else usage missing value for --release; exit 1
                    fi;;

        (--local) release="";;

        (*) usage "Unknown argument $1"
            exit 1;;
    esac
    shift
done

if [[ "$release" == v* ]]; then
    echo "$0: do not include the leading 'v' in a release string" >&2
    exit 1
fi

if [ -n "$release" ] && ! wc -w <<<"$release" | grep -qw 1; then
    echo "$0: the release must be a single shell 'word'" >&2
    exit 1
fi

nl=$'\n'

# compares two semver-sans-leading-v strings.
# Both must have non-empty major.minor.patch;
# second must not have any prerelease or build metadata.
function version_leq() {
    red1=${1%%-*}
    red1=${red1%%+*}
    (echo "$red1"; echo "$2") | sort -CV
}

function clear_img_repo() (
    set +o pipefail
    docker images --format "table {{.Repository}}\t{{.Tag}}\t{{.CreatedAt}}" $1 | fgrep -v '<none>' | grep -vw REPOSITORY | while read name tag rest; do
        docker rmi $name:$tag
    done
)

: Ensure directory snaps exists, snaps/snap does not

if [ -d snaps ]; then
    : snaps/ is an existing directory
    if [ -a snaps/snap ]
    then rm -rf snaps/snap
    fi
elif [ -a snaps ]; then
    echo "snaps exists but it is not a directory" >&2
    exit 1
else
    mkdir snaps
fi

: Build the container images, no push

clear_img_repo ko.local/test-requester
clear_img_repo my-registry/my-namespace/test-requester
clear_img_repo my-registry/my-namespace/test-launcher
if [ -z "$release" ] || version_leq "$release" 0.8.1; then
    make build-test-requester-local
    make build-test-launcher-local
fi


if [ -z "$release" ]; then
    clear_img_repo ko.local/dual-pods-controller
    clear_img_repo my-registry/my-namespace/dual-pods-controller
    clear_img_repo ko.local/launcher-populator
    clear_img_repo my-registry/my-namespace/launcher-populator
    make build-controller-local
    make build-populator-local
fi

: Set up the kind cluster

kind delete cluster --name fmatest
kind create cluster --name fmatest --config - <<EOF
kind: Cluster
apiVersion: kind.x-k8s.io/v1alpha4
kubeadmConfigPatches:
- |
  apiVersion: kubeadm.k8s.io/v1beta4
  kind: ClusterConfiguration
  ---
  apiVersion: kubelet.config.k8s.io/v1beta1
  kind: KubeletConfiguration
  containerLogMaxSize: 200Mi
  containerLogMaxFiles: 5
nodes:
- role: control-plane
- role: worker
EOF

kubectl wait --for=create sa default
kubectl wait --for condition=Ready node fmatest-control-plane
kubectl wait --for condition=Ready node fmatest-worker

# Display nodes to confirm capacity
kubectl get nodes -o yaml

# Display health, prove we don't have https://kind.sigs.k8s.io/docs/user/known-issues/#pod-errors-due-to-too-many-open-files
kubectl get pods -A -o wide

# Install and basic config for Prometheus Operator

kubectl create -f https://github.com/prometheus-operator/prometheus-operator/releases/download/v0.91.0/bundle.yaml

kubectl wait --for=condition=Established crd/prometheuses.monitoring.coreos.com --timeout=60s
kubectl wait --for=condition=Established crd/podmonitors.monitoring.coreos.com --timeout=30s

kubectl apply -f - <<EOF
apiVersion: v1
kind: ServiceAccount
metadata:
  name: prometheus
---
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata:
  name: prometheus
rules:
- apiGroups: [""]
  resources: ["services", "endpoints", "pods"]
  verbs: ["get", "list", "watch"]
- apiGroups: [""]
  resources: ["configmaps"]
  verbs: ["get"]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata:
  name: prometheus
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: Role
  name: prometheus
subjects:
- kind: ServiceAccount
  name: prometheus
---
apiVersion: monitoring.coreos.com/v1
kind: Prometheus
metadata:
  name: it
spec:
  serviceAccountName: prometheus
  serviceMonitorSelector: {}
  podMonitorSelector: {}
  probeSelector: {}
  scrapeConfigSelector: {}
  scrapeInterval: "10s"
  enableAdminAPI: true
---
apiVersion: monitoring.coreos.com/v1
kind: PodMonitor
metadata:
  name: prom
spec:
  podMetricsEndpoints:
  - port: web
  selector:
    matchLabels: {"app.kubernetes.io/name": "prometheus"}
---
apiVersion: monitoring.coreos.com/v1
kind: PodMonitor
metadata:
  name: scrape-me
spec:
  podMetricsEndpoints:
  - port: metrics
  selector:
    matchLabels: {"scrape": "true"}
EOF

# back to non-Prometheus stuff

kubectl apply -f - <<EOF
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata:
  name: testreq
rules:
- apiGroups:
  - "fma.llm-d.ai"
  resources:
  - inferenceserverconfigs
  - launcherconfigs
  verbs:
  - get
  - list
  - watch
- apiGroups:
  - ""
  resourceNames:
  - gpu-map
  - gpu-allocs
  resources:
  - configmaps
  verbs:
  - update
  - patch
  - get
  - list
  - watch
- apiGroups:
  - ""
  resources:
  - configmaps
  verbs:
  - create
- apiGroups:
  - ""
  resources:
  - pods
  verbs:
  - get
  - list
  - watch
EOF

kubectl create rolebinding testreq --role=testreq --serviceaccount="$(kubectl get sa default -o jsonpath='{.metadata.namespace}')":testreq

kubectl create sa testreq

kubectl apply -f - <<EOF
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata:
  name: testlauncher
rules:
- apiGroups:
  - ""
  resourceNames:
  - gpu-map
  resources:
  - configmaps
  verbs:
  - get
  - list
  - watch
- apiGroups:
  - ""
  resources:
  - pods
  verbs:
  - get
  - patch
EOF

kubectl create rolebinding testlauncher --role=testlauncher --serviceaccount="$(kubectl get sa default -o jsonpath='{.metadata.namespace}')":testlauncher

kubectl create sa testlauncher
kubectl create cm gpu-map
kubectl get nodes -o name | sed 's%^node/%%' | while read node; do
    kubectl label node $node nvidia.com/gpu.present=true nvidia.com/gpu.product=NVIDIA-L40S nvidia.com/gpu.count=2 --overwrite=true
    kubectl patch node $node --subresource status -p '{"status": {"capacity": {"nvidia.com/gpu": 2}, "allocatable": {"nvidia.com/gpu": 2} }}'
done

: Examine free space on kind cluster nodes

df -h
docker exec fmatest-worker        df -h -P /dev/shm /var/lib/containerd
docker exec fmatest-control-plane df -h -P /dev/shm /var/lib/containerd

if [ -z "$release" ] || version_leq "$release" 0.8.1; then
    : Load the container images into the kind cluster

    make load-test-requester-local
    make load-test-launcher-local
    if [ -z "$release" ]; then
	make load-controller-local
	make load-populator-local
    fi
else
    : The release includes all the needed container images
fi


: Populate GPU map for testing

gi=0
kubectl get nodes -o name | sed 's%^node/%%' | while read node; do
    let gi1=gi+1
    kubectl patch cm gpu-map -p "data:${nl} ${node}: '{\"GPU-$gi\": 0, \"GPU-$gi1\": 1 }'"
    let gi=gi1+1
done

: Deploy FMA controllers

if [ -z "$release" ]; then
    what=(--image-tag "$(make echo-var VAR=IMAGE_TAG)"
          --oci-registry "$(make echo-var VAR=CONTAINER_IMG_REG)"
          --chart-set dualPodsController.verbosity=5
          --chart-set launcherPopulator.verbosity=5
         )
else
    what=(--release "$release")
    case "$release" in
        (0.[2-6].*) ;;
        (*) what+=(
            --chart-set dualPodsController.verbosity=5
            --chart-set launcherPopulator.verbosity=5
            ) ;;
    esac
fi

./scripts/install-fma.sh \
    "${what[@]}" \
    --ensure-node-view-cluster-role node-viewer \
    --install-crds true \
    --install-admission-policies true \
    --chart-set global.produceCoverdata=true \


: Run launcher-based E2E tests

FMA_NAMESPACE=default \
MKOBJS_SCRIPT=./test/e2e/mkobjs.sh \
FMA_CHART_INSTANCE_NAME=fma \
FMA_RELEASE="$release" \
READY_TARGET=1 \
POLICIES_ENABLED=true \
./test/e2e/test-cases.sh

echo "Taking a Prometheus snapshot"

scripts/take-prom-snapshot.sh default prometheus-it-0 9090 snaps/snap
