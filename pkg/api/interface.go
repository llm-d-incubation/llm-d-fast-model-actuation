/*
Copyright 2025 The llm-d Authors.

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

	http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
*/

package api

// In the "dual Pod" technique, clients/users create a server-requesting Pod
// that describes one desired inference server Pod but when it runs is actually
// just a stub. A dual-pods controller manages
// server-providing Pods that actually run the inference servers.

// The server-requesting Pod
// can be queried to discover the set of accelerators (e.g., GPUs)
// that it is associated with.
// Once the server-requesting Pod's container named "inference-server"
// is running, the controller will rapidly poll that container until this query
// successfully returns a result.

// ServerPatchAnnotationName is the name of an annotation that a
// server-requesting Pod used to carry to ask for a direct (not
// launcher-based) server-providing Pod, defined by a patch to the
// server-requesting Pod. Direct server-providing Pods are no longer
// supported: the dual-pods controller reports an error in the status of a
// server-requesting Pod that has this annotation and lacks the
// 'InferenceServerConfigAnnotationName' annotation.
const ServerPatchAnnotationName = "dual-pods.llm-d.ai/server-patch"

// InferenceServerConfigAnnotationName is the name of an annotation on the
// server-requesting Pod. The value of the annotation is the name of the
// InferenceServerConfig object that the server-providing Pod uses.
const InferenceServerConfigAnnotationName = "dual-pods.llm-d.ai/inference-server-config"

// StatusAnnotationName is the name of an annotation that the dual-pods controller
// maintains reporting the ServerRequestingPodStatus. The value of this annotation is the
// JSON rendering of the status.
const StatusAnnotationName = "dual-pods.llm-d.ai/status"

// ServerRequestingPodStatus is the status of a server-requesting Pod with respect
// to the dual-pods technique.
type ServerRequestingPodStatus struct {
	// Errors reports problems in the input state.
	Errors []string
}

// InferenceServerContainerName is the name of the container that stands in
// for the inference server in a server-requesting Pod, and of the container
// that runs the launcher in a launcher-based server-providing Pod.
const InferenceServerContainerName = "inference-server"

// AdminPortAnnotationName is the name of an annotation whose value
// is the name of the port on the "inference-server" container to be
// queried to get the set of associated accelerators.
const AdminPortAnnotationName = "dual-pods.llm-d.ai/admin-port"

// AdminPortDefaultValue is the default port number of the server-requesting pod
// to be queried to get the set of associated accelerators.
const AdminPortDefaultValue = "8081"

// AcceleratorsAnnotationName is the name of an annotation that the dual-pods controller
// maintains on both server-requesting and server-providing Pods.
// This annotation is purely FYI emitted by the dual-pods controller
// (it does not rely on this annotation for anything).
// External consumers may read it for their own purposes; for example,
// the launcher-based e2e test reads it to pin the GPU UUID when running on OpenShift.
const AcceleratorsAnnotationName string = "dual-pods.llm-d.ai/accelerators"

// LauncherBasedAnnotationName is the name of an annotation that indicates that
// a server-providing Pod is launcher-based.
const LauncherBasedAnnotationName string = "dual-pods.llm-d.ai/launcher-based"

// DualLabelName is the name of a label that the dual-pods controller
// maintains on the server-requesting and server-providing Pods.
// While bound, this label is present and its value is the name of the
// corresponding other Pod;
// while unbound, this label is absent.
// This label is purely FYI emitted by the dual-pods controller
// (it does not rely on this label for anything).
const DualLabelName string = "dual-pods.llm-d.ai/dual"

// InstanceLabelName is the name of a label that the dual-pods controller
// maintains on server-requesting Pods.
// While bound to a launcher-based server-providing Pod, this label is present
// and its value is the instance ID of the vLLM instance;
// while unbound, or when the server-providing Pod is not launcher-based,
// this label is absent.
// This label is purely FYI emitted by the dual-pods controller
// (it does not rely on this label for anything).
const InstanceLabelName string = "dual-pods.llm-d.ai/instance"

// SleepingLabelName is the name of a label that the dual-pods controller
// maintains on server-providing Pods.
// This value of this label is "true" or "false",
// according to what the controller knows.
// In the case of a launcher: the value is "false" when the controller knows
// that the launcher has a vLLM instance that is awake, "true" otherwise.
// This label is purely FYI emitted by the dual-pods controller
// (it does not rely on this label for anything).
const SleepingLabelName string = "dual-pods.llm-d.ai/sleeping"

// SleepState is what HTTP GET /is_sleeping on an inference server
// returns (as JSON).
type SleepState struct {
	IsSleeping bool `json:"is_sleeping"`
}
