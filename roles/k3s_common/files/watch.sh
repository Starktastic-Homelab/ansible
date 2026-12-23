#!/bin/sh
# usage: watch.sh <app> <ns> <selector>; 60 samples, 15 s apart (6 min).
for i in $(seq 1 60); do
  date -u +%T
  k3s kubectl -n argocd get application "$1" \
    -o jsonpath='{.status.sync.status} {.status.health.status} {.status.sync.revisions}{"\n"}'
  f='{range .items[*]}{.metadata.name} {.status.phase} {.status.containerStatuses[*].restartCount}'
  f="$f"' {.spec.volumes[*].persistentVolumeClaim.claimName} {.spec.containers[*].image}{"\n"}{end}'
  k3s kubectl -n "$2" get pods -l "$3" -o jsonpath="$f"
  sleep 15
done
