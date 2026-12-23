#!/bin/sh
# usage: lock.sh acquire|release <op-suffix> <owner>
# A person's maintenance lock on VM300, operation storage-cutover:<op-suffix>. deploy.yml installs this file and
# maintenance_lock.py to /var/lib/homelab-maintenance/bin/. The nonce stays in operation.json: never printed.
set +x # sh -x would print the nonce
set -eu
root=/var/lib/homelab-maintenance
if [ "$(id -u)" -eq 0 ]; then
  PATH=/usr/sbin:/usr/bin:/sbin:/bin
else
  root="${LOCK_SH_TEST_ROOT:?not root: run it as root}" # test hook, honoured only when not root
fi
usage() {
  echo "usage: lock.sh acquire|release <op-suffix> <owner>" >&2
  exit 2
}
[ $# -eq 3 ] || usage
case "$2" in '' | *[!a-z0-9:-]*) usage ;; esac
helper="$root/bin/maintenance_lock.py"
HOMELAB_RUNNER_INSTANCE="$(cat "$root/runner-instance")"
MAINTENANCE_OWNER="$3"
export HOMELAB_RUNNER_INSTANCE MAINTENANCE_OWNER
case "$1" in
  acquire)
    test ! -e "$root/operation.json"
    python3 -I "$helper" acquire --root "$root" --operation "storage-cutover:$2" >/dev/null
    python3 -I -c 'import json,sys;d=json.load(open(sys.argv[1]));print(d["operation"],d["owner"],d["created_at"])' \
      "$root/operation.json"
    ;;
  release)
    # Owner and operation must both match before the nonce is read, so this never releases a CI lock.
    MAINTENANCE_NONCE="$(python3 -I -c '
import json, sys
d = json.load(open(sys.argv[1]))
if d.get("owner") != sys.argv[2] or d.get("operation") != sys.argv[3]:
    sys.exit("lock.sh: the record is not this owner and operation")
print(d["nonce"])' "$root/operation.json" "$3" "storage-cutover:$2")"
    export MAINTENANCE_NONCE
    python3 -I "$helper" release --root "$root"
    test ! -e "$root/operation.json" && echo released
    ;;
  *) usage ;;
esac
