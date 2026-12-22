package main

import (
	"context"
	"flag"
	"fmt"
	"maps"
	"math"
	"net"
	"net/http"
	"os"
	"os/exec"
	"slices"
	"sync/atomic"
	"time"

	"github.com/prometheus/client_golang/prometheus"
	"github.com/spf13/pflag"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/util/sets"
	"k8s.io/apimachinery/pkg/util/wait"
	"k8s.io/client-go/kubernetes"
	"k8s.io/client-go/tools/clientcmd"
	kubemetrics "k8s.io/component-base/metrics"
	"k8s.io/component-base/metrics/legacyregistry"
	"k8s.io/klog/v2"
	"k8s.io/utils/ptr"

	"github.com/llm-d-incubation/llm-d-fast-model-actuation/pkg/api"
	"github.com/llm-d-incubation/llm-d-fast-model-actuation/pkg/controller/common"
	dpctlr "github.com/llm-d-incubation/llm-d-fast-model-actuation/pkg/controller/dual-pods"
)

const clientName = "monitor-instances"

func main() {
	loadingRules := clientcmd.NewDefaultClientConfigLoadingRules()
	overrides := &clientcmd.ConfigOverrides{}

	klog.InitFlags(flag.CommandLine)
	pflag.CommandLine.AddGoFlagSet(flag.CommandLine)
	AddKubeClientFlags(*pflag.CommandLine, loadingRules, overrides)
	pflag.Parse()

	ctx := context.Background()
	logger := klog.FromContext(ctx)

	ns := overrides.Context.Namespace
	if len(ns) == 0 {
		logger.Error(nil, "You must specify a Kubernetes namespace to monitor")
		os.Exit(1)
	}

	restConfig, err := clientcmd.NewNonInteractiveDeferredLoadingClientConfig(loadingRules, overrides).ClientConfig()
	if err != nil {
		klog.Fatal(err)
	}
	if len(restConfig.UserAgent) == 0 {
		restConfig.UserAgent = clientName
	} else {
		restConfig.UserAgent += "/" + clientName
	}

	kubeClient := kubernetes.NewForConfigOrDie(restConfig)
	httpLatencySecsHistograms := kubemetrics.NewHistogramVec(&kubemetrics.HistogramOpts{
		Namespace:      "fma",
		Subsystem:      "http",
		Name:           "latency_seconds",
		Help:           "Latency of HTTP call from DPC",
		Buckets:        []float64{0.001, 0.01, 0.1, 1, 2, 3, 5, 10, 30, 90, 270, 810},
		StabilityLevel: kubemetrics.ALPHA,
	}, []string{"purpose", "method", "exported_namespace", "status_code"})
	legacyregistry.MustRegister(httpLatencySecsHistograms)
	if httpLatencySecsHistograms.MetricVec == nil {
		panic("HV has nil metric vec")
	}
	httpLatencySecondsCube, err := httpLatencySecsHistograms.CurryWith(prometheus.Labels{"exported_namespace": ns})
	if err != nil {
		klog.Fatal(err)
	}

	fwds := portForwards{}
	nextLocalPort := int(18001)

	for {
		itStart := time.Now().Format(time.RFC3339)
		inRpt := getInstancesReport(ctx, loadingRules, overrides, kubeClient, ns, httpLatencySecondsCube, fwds, &nextLocalPort)
		lnPrefixLen, iscnPrefixLen := inRpt.getPrefixLengths()
		_, _ = fmt.Printf("\n%s\n", itStart)
		launcherNamesSorted := sets.List(sets.KeySet(inRpt))
		for _, ln := range launcherNamesSorted {
			lr := inRpt[ln]
			_, _ = fmt.Print(ln[lnPrefixLen:])
			for _, inst := range lr.instances {
				fmt.Print("\t" + inst.iscName[iscnPrefixLen:])
				if inst.awake == nil {
					fmt.Print(" ?")
				} else if *inst.awake {
					fmt.Print(" A")
				} else {
					fmt.Print(" s")
				}
			}
			fmt.Println()
		}
		_, _ = fmt.Println()
		time.Sleep(time.Second * 2)
	}
}

// maps launcher name to map from launcher port to local port
type portForwards map[string]map[int]portForward

type portForward struct {
	localPort int
	cancel    func()
	stopped   *atomic.Bool
}

// maps launcher name to launcherReport
type instancesReport map[string]launcherReport

type launcherReport struct {
	instances []instanceReport
}

type instanceReport struct {
	iscName string
	awake   *bool
}

const localhost = "127.0.0.1"

func getInstancesReport(ctx context.Context,
	loadingRules *clientcmd.ClientConfigLoadingRules, overrides *clientcmd.ConfigOverrides,
	kubeClient kubernetes.Interface, ns string,
	httpLatencySecondsCube prometheus.ObserverVec,
	fwds portForwards, nextLocalPort *int,
) instancesReport {
	logger := klog.FromContext(ctx)

	launchers := listLaunchers(ctx, kubeClient, ns)
	ans := instancesReport{}
	for _, launcher := range launchers {
		if launcher.Status.PodIP == "" {
			logger.V(3).Info("Launcher has empty PodIP", "launcher", launcher.Name)
			continue
		}
		localServicePort, err := getFwd(ctx, loadingRules, overrides, fwds, ns, launcher.Name, common.LauncherServicePort, nextLocalPort)
		if err != nil {
			logger.Error(err, "Unable to port-forward launcher", "launcher", launcher.Name)
			continue
		}
		launcherBaseURL := fmt.Sprintf("http://%s:%d", localhost, localServicePort)
		lc, err := dpctlr.NewLauncherClient(launcherBaseURL, httpLatencySecondsCube)
		if err != nil {
			logger.Error(err, "Unable to create LauncherClient", "launcher", launcher.Name)
			continue
		}
		inSts, err := lc.ListInstances(ctx)
		if err != nil {
			logger.Error(err, "Unable to list instances", "launcher", launcher.Name)
			continue
		}
		logger.V(4).Info("Got instance list", "namespace", ns, "launcher", launcher.Name, "instances", inSts.Instances)
		inRpts := []instanceReport{}
		for _, inSt := range inSts.Instances {
			iscName := inSt.Annotations[dpctlr.VllmConfigISCNameAnnotationKey]
			infPort, err := dpctlr.GetVLLMInstancePort(inSt)
			if err != nil {
				logger.Error(err, "Unable to extract inference port", "launcher", launcher.Name, "instance", inSt.InstanceID)
				continue
			}
			localInfPort, err := getFwd(ctx, loadingRules, overrides, fwds, ns, launcher.Name, int(infPort), nextLocalPort)
			if err != nil {
				logger.Error(err, "Unable to forward inference port", "launcher", launcher.Name, "instance", inSt.InstanceID)
				continue
			}
			queryURL := fmt.Sprintf("http://%s:%d/is_sleeping", localhost, localInfPort)
			var sleepState api.SleepState
			var awake *bool
			_, err = dpctlr.DoHTTP(ctx, "query_sleeping", http.MethodGet, queryURL, nil, httpLatencySecondsCube, nil, dpctlr.HTTPResultConsumer{JSON: &sleepState})
			if err != nil {
				logger.Error(err, "Unable to query sleep state", "launcher", launcher.Name, "instance", inSt.InstanceID)
			} else {
				awake = ptr.To(!sleepState.IsSleeping)
			}
			inRpt := instanceReport{
				iscName: iscName,
				awake:   awake,
			}
			inRpts = append(inRpts, inRpt)
			logger.V(4).Info("Added instance report", "launcher", launcher.Name, "iscName", inRpt.iscName, "awake", inRpt.awake)
		}
		ans[launcher.Name] = launcherReport{instances: inRpts}
	}
	return ans
}

func listLaunchers(ctx context.Context, kubeClient kubernetes.Interface, ns string) []corev1.Pod {
	logger := klog.FromContext(ctx)
	ls := fmt.Sprintf("%s=%s,%s", common.ComponentLabelKey, common.LauncherComponentLabelValue, common.LauncherConfigNameLabelKey)
	list, err := kubeClient.CoreV1().Pods(ns).List(ctx, metav1.ListOptions{LabelSelector: ls})
	if err != nil {
		logger.Error(err, "Failed to list launcher Pods")
		return []corev1.Pod{}
	}
	return list.Items
}

func getFwd(ctx context.Context, loadingRules *clientcmd.ClientConfigLoadingRules, overrides *clientcmd.ConfigOverrides, fwds portForwards, ns, launcherName string, launcherPort int, nextLocalPort *int) (int, error) {
	if fwd, have := fwds[launcherName][launcherPort]; have {
		if fwd.stopped.Load() {
			delete(fwds[launcherName], launcherPort)
			klog.FromContext(ctx).V(3).Info("Forgot stopped forward", "launcher", launcherName, "launcherPort", launcherPort, "localPort", fwd.localPort)
		} else {
			return fwd.localPort, nil
		}
	}
	localPort := *nextLocalPort
	logger := klog.FromContext(ctx).WithValues("launcher", launcherName, "launcherPort", launcherPort, "localPort", localPort)
	fwdCtx, fwdCancel := context.WithCancel(klog.NewContext(ctx, logger))
	args := []string{
		"port-forward",
		"-n", ns,
		"pod/" + launcherName,
		fmt.Sprintf("%d:%d", localPort, launcherPort),
	}
	if overrides.CurrentContext != "" {
		args = slices.Concat([]string{"--context", overrides.CurrentContext}, args)
	}
	if loadingRules.ExplicitPath != "" {
		args = slices.Concat([]string{"--kubeconfig", loadingRules.ExplicitPath}, args)
	}
	fwdCmd := exec.CommandContext(fwdCtx, "kubectl", args...)
	// fwdCmd.Stdout = os.Stdout
	fwdCmd.Stderr = os.Stderr
	*nextLocalPort = 1 + *nextLocalPort
	err := fwdCmd.Start()
	if err != nil {
		fwdCancel()
		return 0, err
	}
	logger.V(3).Info("Succeeded to start port-forward", "cmd", fwdCmd)
	stopped := new(atomic.Bool)
	go func() {
		err := fwdCmd.Wait()
		stopped.Store(true)
		if err != nil {
			logger.Error(err, "The port-forward command failed")
		}
		fwdCancel()
	}()
	tgt := fmt.Sprintf("127.0.0.1:%d", localPort)
	time.Sleep(time.Second / 4)
	err = wait.PollUntilContextTimeout(fwdCtx, time.Second/2, time.Second*10, false, func(ctx context.Context) (done bool, err error) {
		conn, err := net.Dial("tcp", tgt)
		if conn != nil {
			defer func() { _ = conn.Close() }()
		}
		if err != nil {
			logger.V(3).Info("Could not yet connect to forwarded port")
			return false, nil
		}
		logger.V(3).Info("Succeeded to connect to forwarded port")
		return true, nil
	})
	if err != nil {
		fwdCancel()
		return 0, fmt.Errorf("could not connect to forwarded port (local=%d): %w", localPort, err)
	}
	if fwds[launcherName] == nil {
		fwds[launcherName] = map[int]portForward{}
	}
	fwds[launcherName][launcherPort] = portForward{localPort, fwdCancel, stopped}
	return localPort, nil
}

func (inRpt instancesReport) getPrefixLengths() (int, int) {
	launcherNames := slices.Collect(maps.Keys(inRpt))
	iscNames := sets.New[string]()
	for _, lnRpt := range inRpt {
		for _, inRpt := range lnRpt.instances {
			iscNames.Insert(inRpt.iscName)
		}
	}
	return longestCommonPrefixLen(launcherNames), longestCommonPrefixLen(iscNames.UnsortedList())
}

func AddKubeClientFlags(flags pflag.FlagSet, loadingRules *clientcmd.ClientConfigLoadingRules, overrides *clientcmd.ConfigOverrides) {
	flags.StringVar(&loadingRules.ExplicitPath, "kubeconfig", loadingRules.ExplicitPath, "Path to the kubeconfig file to use")
	flags.StringVar(&overrides.CurrentContext, "context", overrides.CurrentContext, "The name of the kubeconfig context to use")
	flags.StringVarP(&overrides.Context.Namespace, "namespace", "n", overrides.Context.Namespace, "The name of the Kubernetes Namespace to work in (NOT optional)")
}

func longestCommonPrefixLen(strings []string) int {
	minLength := math.MaxInt
	for _, str := range strings {
		minLength = min(minLength, len(str))
	}
	if minLength == math.MaxInt {
		return 0
	}
	str0 := strings[0]
	diffIdx := binarySearch(0, minLength, func(i int) bool {
		for _, str := range strings[1:] {
			if str0[:i] != str[:i] {
				return true
			}
		}
		return false
	})
	return max(min(diffIdx-1, minLength-4), 0)
}

// binarySearch returns the lowest index in [min,max] for which test returns true,
// max if test returns false for all.
func binarySearch(min, max int, test func(int) bool) int {
	if test(min) {
		return min
	}
	for min < max {
		mid := (min + max + 1) / 2
		if !test(mid) {
			min = mid
		} else if max == mid {
			return max
		} else {
			max = mid
		}
	}
	return min
}
