#!/usr/bin/env python3
"""Package an extracted redroid 12 (Android 12, SDK 31, arm64) rootfs
for import into the twoyi fork (RamdiskImporter / kr64) and publish as a
tar.gz + ROOTFS_MANIFEST.json.

The source tree is the unpacked `crane export --platform linux/arm64
redroid/redroid:12.0.0-latest -` filesystem. Transformations (the minimum
needed for the no-chroot kr64 illusion + Android app import):

  * absolute symlink targets are rewritten to guest-relative targets
    (the host kernel follows an absolute link mid-walk outside the rootfs;
    the app importer's sidecar materializer also anchors absolutes, so the
    tree works for both tar-extract and sidecar-import paths);
  * modes are normalized like the upstream preload flow
    (`chmod -R u+rwX,go+rX,go-w .`, `u+x` under system/bin, 0755 on init);
  * packed as GNU tar + gzip (the importer detects gzip -> tar).

Provenance (Docker image digest, tarball sha256, fingerprint, SDK) is
written to ROOTFS_MANIFEST.json for the CI provenance gate.
"""
import argparse
import gzip
import hashlib
import json
import os
import shutil
import stat
import sys
import tarfile
import time

ROOTFS_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def sha256_file(path, chunk=1024 * 1024):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def rewrite_absolute_symlinks(root):
    """Rewrite every absolute symlink target to a guest-relative target."""
    n_abs = 0
    n_total = 0
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        # os.walk lists symlinked dirs in dirnames; inspect them as links
        entries = list(dirnames) + list(filenames)
        for name in entries:
            p = os.path.join(dirpath, name)
            try:
                target = os.readlink(p)
            except OSError:
                continue
            n_total += 1
            if not target.startswith("/"):
                continue
            rel_dir = os.path.relpath(dirpath, root)
            if rel_dir == ".":
                rel_dir = ""
            stripped = target.lstrip("/")
            if stripped == "":
                new_target = "."
            else:
                new_target = os.path.relpath(stripped, start=rel_dir if rel_dir else ".")
            os.unlink(p)
            os.symlink(new_target, p)
            n_abs += 1
    return n_total, n_abs


def normalize_modes(root):
    """chmod -R u+rwX,go+rX,go-w . ; u+x system/bin; 0755 init system/bin/init"""
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        for name in dirnames + filenames:
            p = os.path.join(dirpath, name)
            try:
                st = os.lstat(p)
            except OSError:
                continue
            if stat.S_ISLNK(st.st_mode):
                continue
            mode = stat.S_IMODE(st.st_mode)
            if stat.S_ISDIR(st.st_mode):
                mode = (mode | 0o700 | 0o055) & ~0o022
            else:
                mode = (mode | 0o600 | 0o044) & ~0o022
                # preserve X for owner if any exec bit was set
                if st.st_mode & 0o111:
                    mode |= 0o100
            try:
                os.chmod(p, mode)
            except OSError:
                pass
    bin_dir = os.path.join(root, "system", "bin")
    for dirpath, dirnames, filenames in os.walk(bin_dir, followlinks=False):
        for name in filenames:
            p = os.path.join(dirpath, name)
            if os.path.islink(p) or not os.path.isfile(p):
                continue
            try:
                mode = stat.S_IMODE(os.stat(p).st_mode)
                os.chmod(p, mode | 0o100)
            except OSError:
                pass
    for rel in ("init", os.path.join("system", "bin", "init")):
        p = os.path.join(root, rel)
        if os.path.exists(p):
            try:
                os.chmod(p, 0o755)
            except OSError:
                pass


def read_prop(root, rel, key):
    p = os.path.join(root, rel)
    try:
        with open(p, "r", errors="replace") as f:
            for line in f:
                line = line.strip()
                if line.startswith(key + "="):
                    return line.split("=", 1)[1]
    except OSError:
        pass
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", required=True, help="extracted redroid rootfs directory")
    ap.add_argument("--out-dir", required=True, help="output directory")
    ap.add_argument("--work", default=None, help="staging dir (default: <out-dir>/stage)")
    ap.add_argument("--asset-name", default="twoyi-android12-aosp-arm64-redroid12-r1.tar.gz")
    ap.add_argument("--image-digest", required=True, help="linux/arm64 manifest digest of redroid image")
    ap.add_argument("--image-ref", default="redroid/redroid:12.0.0-latest")
    ap.add_argument("--lineage", default="redroid12",
                    help="manifest lineage tag (redroid12 for 32+64, redroid12-64 for 64-bit-only)")
    ap.add_argument("--compresslevel", type=int, default=6)
    args = ap.parse_args()

    src = os.path.abspath(args.src)
    out_dir = os.path.abspath(args.out_dir)
    os.makedirs(out_dir, exist_ok=True)
    stage = os.path.abspath(args.work) if args.work else os.path.join(out_dir, "stage")
    if os.path.exists(stage):
        print("removing old stage", stage)
        shutil.rmtree(stage)
    print("copying", src, "->", stage)
    t0 = time.time()
    shutil.copytree(src, stage, symlinks=True)
    print("copied in %.1fs" % (time.time() - t0))

    # provenance identity from the image's own build.prop
    release = read_prop(stage, "system/build.prop", "ro.build.version.release")
    sdk = read_prop(stage, "system/build.prop", "ro.build.version.sdk")
    abi = read_prop(stage, "system/build.prop", "ro.product.cpu.abi")
    fp = read_prop(stage, "system/build.prop", "ro.build.fingerprint")
    if not fp:
        brand = read_prop(stage, "system/build.prop", "ro.product.brand") or "Android"
        device = read_prop(stage, "system/build.prop", "ro.product.device") or "redroid"
        rel = release or "12"
        build_id = read_prop(stage, "system/build.prop", "ro.build.id") or "unknown"
        fp = "%s/%s/%s:%s/%s:userdebug/test-keys" % (brand, read_prop(stage, "system/build.prop", "ro.product.name") or device, device, rel, build_id)

    print("rewriting absolute symlinks...")
    n_total, n_abs = rewrite_absolute_symlinks(stage)
    print("symlinks: total=%d absolute_rewritten=%d" % (n_total, n_abs))
    print("normalizing modes...")
    normalize_modes(stage)

    out_path = os.path.join(out_dir, args.asset_name)
    print("packing", out_path, "(gzip level %d)" % args.compresslevel)
    t0 = time.time()
    with tarfile.open(out_path, "w:gz", compresslevel=args.compresslevel, format=tarfile.GNU_FORMAT) as tf:
        for name in sorted(os.listdir(stage)):
            tf.add(os.path.join(stage, name), arcname=name, recursive=True)
    print("packed in %.1fs" % (time.time() - t0))

    tsha = sha256_file(out_path)
    size = os.path.getsize(out_path)
    manifest = {
        "role": "Android 12 arm64 AOSP guest rootfs for twoyi kr64 (extracted from redroid image)",
        "lineage": args.lineage,
        "redroid_image": args.image_ref,
        "redroid_image_digest": args.image_digest,
        "fingerprint": fp,
        "android_release": release,
        "sdk": int(sdk) if sdk and sdk.isdigit() else sdk,
        "abi": abi,
        "symlinks": n_total,
        "absolute_symlinks_rewritten_relative": n_abs,
        "tarball": args.asset_name,
        "tarball_sha256": tsha,
        "tarball_bytes": size,
        "note": "Extracted from the %s linux/arm64 container filesystem; absolute symlinks rewritten guest-relative; modes normalized; packed tar.gz." % args.image_ref,
    }
    mpath = os.path.join(out_dir, "ROOTFS_MANIFEST.json")
    with open(mpath, "w") as f:
        json.dump(manifest, f, indent=2)
        f.write("\n")
    print("manifest:", mpath)
    print(json.dumps(manifest, indent=2))
    print("asset: %s (%d bytes, sha256 %s)" % (out_path, size, tsha))


if __name__ == "__main__":
    main()
