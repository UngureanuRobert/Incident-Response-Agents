# ADR-006: One runtime contract over Docker and Kubernetes

**Status:** accepted

## Decision
The lab platform exposes Kubernetes-like primitives — revisions, rollback, restart, start/stop, one-off jobs, runtime events and
container metrics — over a runtime backend. Docker Compose is the default for laptops. In the Kubernetes variant (kind/k3s locally,
AKS in Azure) the same lab runs as Deployments; workload state, events and rollout history come from the Kubernetes API, and RBAC
ServiceAccounts replace the read/write tokens.

## Rollout semantics
- **Docker:** a deploy is surge-first, like a single-replica rolling update with `maxSurge: 1`. The new container starts next to
  the old one with the same network aliases and the old one is retired (SIGTERM, in-flight requests drain) once the new one is
  healthy. A good release therefore causes no error blip, so alerts fire on the fault itself and not on the rollout. A release
  that never becomes healthy within 40 s still replaces the old container: the lab has no second replica to keep serving, which
  is how a broken release becomes an outage. Workloads with host port bindings (only the gateway) are recreated instead.
- **Kubernetes:** the Deployments use the default rolling update. A release that crashes at start-up never becomes ready, so the
  old pod keeps serving and the incident shows up as a stalled rollout (`CrashLoopBackOff` on the new ReplicaSet) instead of an
  outage. The bad-config scenarios therefore behave differently on Kubernetes; the benchmark numbers come from the Docker lab.
- The lab reset restores every workload to revision 1 with a visible `rollback` (actor `lab-reset`), so the change feed always
  agrees with what is running.

## Why
Reviewers can run everything with one `docker compose up`; the flagship variant is still real Kubernetes.
