#!/usr/bin/env python3
"""Build the pinned host i915 driver against the pinned Proxmox kernel's headers.

Reads i915_sriov_version, i915_sriov_pinned_kernel and the Proxmox apt repository
(the pin's renovate comment) from group_vars/proxmox_hosts/i915_sriov.yml. Downloads
the kernel's headers package (checked against the repository index) and the same
driver release the role installs, unpacks both without installing anything, and runs
the module build DKMS runs. A driver that cannot build for the kernel fails here, on
the pull request, instead of in the kernel's postinst on the host.
"""

import argparse
import gzip
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request
from pathlib import Path

# Same URL as the role default i915_sriov_release_url.
DRIVER_URL = "https://github.com/strongtz/i915-sriov-dkms/releases/download/{v}/i915-sriov-dkms_{v}_amd64.deb"
PIN_RE = re.compile(
    r'^# renovate: datasource=deb depName=\S+ registryUrl=(\S+)\n'
    r'i915_sriov_pinned_kernel:\s*"([^"]+)"',
    re.MULTILINE,
)


def one(pattern, text, what):
    matches = re.findall(pattern, text, re.MULTILINE)
    if len(matches) != 1:
        raise ValueError("Cannot read one %s (found %d)" % (what, len(matches)))
    return matches[0]


def read_settings(text):
    driver = one(r'^i915_sriov_version:\s*"([^"]+)"', text, "i915_sriov_version")
    one(r'^i915_sriov_pinned_kernel:', text, "i915_sriov_pinned_kernel")
    pinned = PIN_RE.findall(text)
    if len(pinned) != 1:
        raise ValueError("i915_sriov_pinned_kernel needs the renovate deb comment with registryUrl directly above it")
    registry, kernel = pinned[0]
    url = urllib.parse.urlsplit(registry)
    query = urllib.parse.parse_qs(url.query)
    if not all(query.get(key) for key in ("suite", "components", "binaryArch")):
        raise ValueError("registryUrl needs suite, components and binaryArch: %s" % registry)
    pool = urllib.parse.urlunsplit((url.scheme, url.netloc, url.path.rstrip("/"), "", ""))
    component = query["components"][0].split(",")[0]
    return {
        "driver": driver,
        "kernel": kernel,
        "index_url": "%s/dists/%s/%s/binary-%s/Packages.gz" % (pool, query["suite"][0], component, query["binaryArch"][0]),
        "pool_url": pool,
    }


def find_package(index_text, name):
    found = []
    for stanza in index_text.split("\n\n"):
        fields = dict(re.findall(r"^([A-Za-z0-9-]+): (.*)$", stanza, re.MULTILINE))
        if fields.get("Package") == name:
            found.append((fields.get("Filename", ""), fields.get("SHA256", "")))
    if len(found) != 1 or not all(found[0]):
        raise ValueError("Expected one %s with Filename and SHA256 in the index, found %d" % (name, len(found)))
    return found[0]


def failure_report(output):
    """Compiler and modpost errors mean the driver; anything else is probably the CI toolchain."""
    errors = [line for line in output.splitlines() if " error:" in line or line.startswith("ERROR: modpost:")]
    if errors:
        return errors[:20]
    return [output[-4000:], "No compiler or modpost error above: look for a CI toolchain fault "
            "(a missing tool or library) before deciding the driver can't build for this kernel"]


def compiler_warning(gcc_line, auto_conf):
    """DKMS on the host builds with the kernel's compiler; say so when CI's differs."""
    # auto.conf leaves strings unquoted (.config quotes them); accept both.
    match = re.search(r'^CONFIG_CC_VERSION_TEXT="?(.*?)"?$', auto_conf, re.MULTILINE)
    kernel_cc = match.group(1) if match else "unknown"
    if kernel_cc == gcc_line:
        return None
    return ("::warning::CI builds with %s but the kernel was built with %s: "
            "this result may not match DKMS on the host" % (gcc_line, kernel_cc))


def download(url, dest):
    with urllib.request.urlopen(url, timeout=120) as response, open(dest, "wb") as out:
        shutil.copyfileobj(response, out)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--settings", default="group_vars/proxmox_hosts/i915_sriov.yml")
    parser.add_argument("--workdir")
    args = parser.parse_args(argv)
    settings = read_settings(Path(args.settings).read_text())
    driver, kernel = settings["driver"], settings["kernel"]
    # Absolute: make -C changes directory, and M= must still find the source.
    work = Path(args.workdir or tempfile.mkdtemp(prefix="i915-build-")).resolve()
    work.mkdir(parents=True, exist_ok=True)

    gcc = subprocess.run(["gcc", "--version"], capture_output=True, text=True, check=True).stdout.splitlines()[0]
    print(gcc)
    with urllib.request.urlopen(settings["index_url"], timeout=120) as response:
        index = gzip.decompress(response.read()).decode()
    filename, sha256 = find_package(index, "proxmox-headers-%s" % kernel)
    headers_deb, driver_deb = work / "headers.deb", work / "driver.deb"
    download("%s/%s" % (settings["pool_url"], filename), headers_deb)
    if hashlib.sha256(headers_deb.read_bytes()).hexdigest() != sha256:
        raise ValueError("SHA256 of %s does not match the repository index" % filename)
    download(DRIVER_URL.format(v=driver), driver_deb)
    for deb, dest in ((headers_deb, work / "headers"), (driver_deb, work / "driver")):
        subprocess.run(["dpkg-deb", "-x", str(deb), str(dest)], check=True)
    warning = compiler_warning(gcc, (work / f"headers/usr/src/linux-headers-{kernel}/include/config/auto.conf").read_text())
    if warning:
        print(warning)
    source = work / "source"
    shutil.copytree(work / f"driver/usr/src/i915-sriov-dkms-{driver}", source)

    build = subprocess.run(
        ["make", "-j%d" % (os.cpu_count() or 1), "-k", "KERNELRELEASE=%s" % kernel,
         "-C", str(work / f"headers/usr/src/linux-headers-{kernel}"), f"M={source}"],
        capture_output=True, text=True,
    )
    if build.returncode != 0 or not (source / "drivers/gpu/drm/i915/i915.ko").is_file():
        print("\n".join(failure_report(build.stdout + build.stderr)))
        print("i915-sriov-dkms %s does NOT build against %s" % (driver, kernel))
        return 1
    print("i915-sriov-dkms %s builds against %s" % (driver, kernel))
    return 0


if __name__ == "__main__":
    sys.exit(main())
