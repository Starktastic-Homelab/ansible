#!/usr/bin/env python3
"""Write the storage-cutover ServiceAccount kubeconfig for the migration tool on VM300 (ADR 0017 D23).

deploy.yml runs this after every deploy, so a control-plane rebuild never needs a hand-minted token. It never prints
the token or the admin credentials. Migration-only: Task 5.9 removes it with the ServiceAccount.
"""
import argparse
import datetime
import os
from pathlib import Path
import stat
import sys
import tempfile
import time

import yaml

NAMESPACE, NAME = 'democratic-csi', 'storage-cutover'
IDENTITY = f'system:serviceaccount:{NAMESPACE}:{NAME}'
POLL = 15
MIN_LIFETIME = datetime.timedelta(days=30)


class Refused(Exception):
    pass


def admin_cluster(path):
    """(server, certificate-authority-data) of the single cluster in the admin kubeconfig."""
    clusters = (yaml.safe_load(Path(path).read_text()) or {}).get('clusters') or []
    if len(clusters) != 1:
        raise Refused(f'admin kubeconfig has {len(clusters)} clusters, expected 1')
    c = clusters[0]['cluster']
    if not c.get('server') or not c.get('certificate-authority-data'):
        raise Refused('admin kubeconfig lacks server or certificate-authority-data')
    return c['server'], c['certificate-authority-data']


def render(server, ca, token):
    return {'apiVersion': 'v1', 'kind': 'Config', 'current-context': 'cutover',
            'clusters': [{'name': 'homelab', 'cluster': {'server': server, 'certificate-authority-data': ca}}],
            'users': [{'name': NAME, 'user': {'token': token}}],
            'contexts': [{'name': 'cutover', 'context': {'cluster': 'homelab', 'user': NAME}}]}


def check_destination(out):
    """Same rule as roles/proxmox_csi_storage: an owner-only real directory, and no symlink at the file."""
    d = os.lstat(out.parent)
    if not stat.S_ISDIR(d.st_mode) or stat.S_IMODE(d.st_mode) not in (0o700, 0o2700):
        raise Refused(f'{out.parent} is not an owner-only directory (0700 or 2700)')
    if os.path.lexists(out) and not stat.S_ISREG(os.lstat(out).st_mode):
        raise Refused(f'{out} exists and is not a regular file')


def write_private(out, text):
    fd, tmp = tempfile.mkstemp(dir=out.parent, prefix='.storage-cutover.')
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'w') as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, out)
    except BaseException:
        os.unlink(tmp)
        raise


class KubernetesCluster:
    """The live API through the kubernetes client (requirements.txt pins it)."""

    def __init__(self, admin_path, server, ca):
        from kubernetes import client, config
        self.client, self.config, self.server, self.ca = client, config, server, ca
        self.core = client.CoreV1Api(config.new_client_from_config(config_file=str(admin_path)))

    def service_account_exists(self):
        try:
            self.core.read_namespaced_service_account(NAME, NAMESPACE)
            return True
        except self.client.ApiException as e:
            if e.status == 404:
                return False
            raise

    def request_token(self, seconds):
        c = self.client
        body = c.AuthenticationV1TokenRequest(spec=c.V1TokenRequestSpec(audiences=[], expiration_seconds=seconds))
        status = self.core.create_namespaced_service_account_token(NAME, NAMESPACE, body).status
        return status.token, status.expiration_timestamp

    def whoami(self, token):
        api = self.config.new_client_from_config_dict(render(self.server, self.ca, token))
        review = self.client.AuthenticationV1Api(api).create_self_subject_review(self.client.V1SelfSubjectReview())
        return review.status.user_info.username


def refresh(args, cluster, clock, sleep, now):
    out = Path(args.out)
    server, ca = admin_cluster(args.admin_kubeconfig)
    check_destination(out)
    cluster = cluster or KubernetesCluster(args.admin_kubeconfig, server, ca)
    start, last = clock(), 'not found'
    while True:
        try:  # right after a rebuild the API can answer 5xx or drop connections; keep waiting, as for a 404
            if cluster.service_account_exists():
                break
            last = 'not found'
        except Exception as e:
            last = type(e).__name__
        if clock() - start >= args.wait:
            raise Refused(f'ServiceAccount {NAMESPACE}/{NAME} unavailable after {args.wait} s (last: {last})')
        sleep(POLL)
    token, expiry = cluster.request_token(args.duration)
    if expiry - now() < MIN_LIFETIME:
        raise Refused(f'token expires {expiry.isoformat()}, under {MIN_LIFETIME.days} days')
    if cluster.whoami(token) != IDENTITY:
        raise Refused(f'the new token does not authenticate as {IDENTITY}')
    check_destination(out)
    write_private(out, yaml.safe_dump(render(server, ca, token), sort_keys=False))
    print(f'Wrote {out}; token expires {expiry.isoformat()}')


def main(argv=None, cluster=None, clock=time.monotonic, sleep=time.sleep,
         now=lambda: datetime.datetime.now(datetime.timezone.utc)):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--admin-kubeconfig', default=os.path.expanduser('~/.kube/config'))
    p.add_argument('--out', default='/maintenance/private/storage-cutover.kubeconfig')
    p.add_argument('--wait', type=int, default=1800, help='seconds to wait for ArgoCD to create the ServiceAccount')
    p.add_argument('--duration', type=int, default=31536000, help='token lifetime in seconds')
    args = p.parse_args(argv)
    try:
        refresh(args, cluster, clock, sleep, now)
        return 0
    except Exception as e:  # report the class and status only: API errors can echo response bodies
        detail = str(e) if isinstance(e, (Refused, OSError)) else (
            f'{type(e).__name__} {getattr(e, "status", "")} {getattr(e, "reason", "")}'.strip())
        print(f'::warning::storage-cutover kubeconfig not refreshed: {detail}')
        return 1


if __name__ == '__main__':
    sys.exit(main())
