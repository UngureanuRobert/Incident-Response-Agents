"""Container metrics exporter (a small cAdvisor/kube-state-metrics stand-in for Docker)."""

from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from prometheus_client.core import CounterMetricFamily, GaugeMetricFamily

from .runtime import Runtime
from .store import Store

log = logging.getLogger("labplatform.exporter")


class ContainerCollector:
    def __init__(self, runtime: Runtime, store: Store, interval: float = 5.0) -> None:
        self.runtime = runtime
        self.store = store
        self.interval = interval
        self.samples: dict[str, dict] = {}
        self._lock = threading.Lock()
        self._pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="stats")

    def run(self) -> None:
        while True:
            started = time.time()
            try:
                self._poll()
            except Exception:
                log.exception("stats poll failed")
            time.sleep(max(0.5, self.interval - (time.time() - started)))

    def _poll(self) -> None:
        workloads = self.runtime.list_status()
        futures = {w["name"]: self._pool.submit(self.runtime.sample, w) for w in workloads}
        samples = {name: fut.result() for name, fut in futures.items()}
        with self._lock:
            self.samples = {k: v for k, v in samples.items() if v}

    def collect(self):
        running = GaugeMetricFamily("container_running", "1 if the workload container is running", labels=["workload", "kind"])
        healthy = GaugeMetricFamily("container_healthy", "1 healthy, 0 unhealthy, -1 no healthcheck", labels=["workload", "kind"])
        mem = GaugeMetricFamily("container_memory_working_set_bytes", "Working set memory", labels=["workload", "kind"])
        mem_limit = GaugeMetricFamily("container_spec_memory_limit_bytes", "Memory limit", labels=["workload", "kind"])
        cpu_limit = GaugeMetricFamily("container_spec_cpu_limit_cores", "CPU limit in cores", labels=["workload", "kind"])
        cpu = CounterMetricFamily("container_cpu_usage_seconds", "Cumulative CPU time of the current container", labels=["workload", "kind"])
        restarts = CounterMetricFamily("container_restarts", "Container restarts (all revisions)", labels=["workload"])
        ooms = CounterMetricFamily("container_oom_events", "OOM kill events (all revisions)", labels=["workload"])
        with self._lock:
            samples = dict(self.samples)
        for workload, s in samples.items():
            labels = [workload, s["kind"]]
            running.add_metric(labels, s["running"])
            healthy.add_metric(labels, s["healthy"])
            if s["memory_limit"]:
                mem_limit.add_metric(labels, s["memory_limit"])
            if s["cpu_limit"]:
                cpu_limit.add_metric(labels, s["cpu_limit"])
            if s["memory_working_set"] is not None:
                mem.add_metric(labels, s["memory_working_set"])
            if s["cpu_seconds"] is not None:
                cpu.add_metric(labels, s["cpu_seconds"])
        counters = {(c["workload"], c["name"]): c["value"] for c in self.store.counters()}
        for workload in samples:
            restarts.add_metric([workload], counters.get((workload, "restarts"), 0.0))
            ooms.add_metric([workload], counters.get((workload, "oom_events"), 0.0))
        yield from (running, healthy, mem, mem_limit, cpu_limit, cpu, restarts, ooms)
