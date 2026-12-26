#!/usr/bin/env python3
"""6-Z595: seed a flattened-APEX rootfs (redroid 12) with the guest-visible /apex tree.

redroid 12 ships its APEXes already flattened as directories under
/system/apex/<dir>/{apex_manifest.pb,bin,lib64,...} while the guest-visible
layout every /system/bin symlink and linkerconfig expects is /apex/<name>/.

This script materializes that layout INSIDE the rootfs (offline, before the
tarball is packed/imported), mirroring what kr64 does at boot prep
(6-Z590/6-Z591) so the rootfs can also be chrooted on an arm64 host to run
the real APEX-aware /apex/com.android.runtime/bin/linkerconfig --target
/linkerconfig/default:

  * apex/<manifest-name>/            REAL directory (DT_DIR)
      <child> -> ../../system/apex/<dir>/<child>     (per top-level entry)
  * apex/<dir> -> <manifest-name>    convenience alias when the directory
                                     name differs from the manifest name
                                     (com.android.vndk.current ->
                                     com.android.vndk.v31)
  * apex/apex-info-list.xml          schema-valid apexd list: modulePath
                                     /apex/<manifest-name>,
                                     preinstalledModulePath /system/apex/<dir>

Idempotent. Only touches paths that do not exist yet or are stale symlinks.
"""
import argparse
import os
import stat
import sys


def read_varint(pb, idx):
    val = 0
    shift = 0
    n = len(pb)
    while True:
        if idx >= n:
            return None, idx
        b = pb[idx]
        idx += 1
        val |= (b & 0x7F) << shift
        if (b & 0x80) == 0:
            return val, idx
        shift += 7
        if shift >= 64:
            return None, idx


def parse_apex_manifest(pb):
    """field 1 name (string), field 2 version (varint), field 5 versionName (string)."""
    idx = 0
    name = None
    version_code = 0
    version_name = ""
    n = len(pb)
    while idx < n:
        tag, idx = read_varint(pb, idx)
        if tag is None or tag == 0:
            return None
        field = tag >> 3
        wire = tag & 7
        if wire == 0:
            v, idx = read_varint(pb, idx)
            if v is None:
                return None
            if field == 2:
                version_code = v
        elif wire == 1:
            if idx + 8 > n:
                return None
            idx += 8
        elif wire == 2:
            ln, idx = read_varint(pb, idx)
            if ln is None or idx + ln > n:
                return None
            raw = pb[idx:idx + ln]
            idx += ln
            if field == 1:
                try:
                    s = raw.decode("utf-8")
                except UnicodeDecodeError:
                    return None
                if not s or not all(0x21 <= ord(c) <= 0x7E for c in s):
                    return None
                name = s
            elif field == 5:
                version_name = raw.decode("utf-8", "replace")
        elif wire == 5:
            if idx + 4 > n:
                return None
            idx += 4
        else:
            return None
    if name is None:
        return None
    return name, version_code, version_name


def xml_escape(s):
    out = []
    for c in s:
        if c == "&":
            out.append("&amp;")
        elif c == "<":
            out.append("&lt;")
        elif c == ">":
            out.append("&gt;")
        elif c == '"':
            out.append("&quot;")
        elif c == "'":
            out.append("&apos;")
        elif ord(c) < 0x20:
            continue
        else:
            out.append(c)
    return "".join(out)


def expose_one(rootfs, dir_name, manifest_name):
    src = os.path.join(rootfs, "system", "apex", dir_name)
    apex_root = os.path.join(rootfs, "apex")
    target = os.path.join(apex_root, manifest_name)
    changed = False
    if os.path.islink(target):
        os.unlink(target)
        changed = True
    if not os.path.exists(target):
        os.makedirs(target, mode=0o755)
        changed = True
    elif not os.path.isdir(target):
        print("WARN: %s exists and is not a directory - skipped" % target, file=sys.stderr)
        return False
    for child in sorted(os.listdir(src)):
        rel = "../../system/apex/%s/%s" % (dir_name, child)
        dst = os.path.join(target, child)
        if os.path.lexists(dst):
            continue
        os.symlink(rel, dst)
        changed = True
    return changed


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rootfs", required=True)
    ap.add_argument("--no-xml", action="store_true")
    args = ap.parse_args()
    rootfs = os.path.abspath(args.rootfs)
    sys_apex = os.path.join(rootfs, "system", "apex")
    apex_root = os.path.join(rootfs, "apex")
    if not os.path.isdir(sys_apex):
        print("ERROR: %s missing" % sys_apex, file=sys.stderr)
        return 1
    if os.path.islink(apex_root):
        os.unlink(apex_root)
    os.makedirs(apex_root, mode=0o755, exist_ok=True)
    infos = []
    seen = set()
    exposed = 0
    for name in sorted(os.listdir(sys_apex)):
        if name.endswith(".apex"):
            continue
        src = os.path.join(sys_apex, name)
        pb = os.path.join(src, "apex_manifest.pb")
        if not os.path.isdir(src) or not os.path.isfile(pb):
            continue
        try:
            with open(pb, "rb") as f:
                parsed = parse_apex_manifest(f.read())
        except OSError:
            parsed = None
        if parsed is None:
            manifest_name, vc, vn = name, 0, ""
        else:
            manifest_name, vc, vn = parsed
        if manifest_name in seen:
            continue
        seen.add(manifest_name)
        if expose_one(rootfs, name, manifest_name):
            exposed += 1
        infos.append((manifest_name, name, vc, vn))
        if manifest_name != name:
            alias = os.path.join(apex_root, name)
            if os.path.islink(alias) or os.path.isfile(alias):
                os.unlink(alias)
            if not os.path.lexists(alias):
                os.symlink(manifest_name, alias)
    if not args.no_xml and infos:
        xml = ['<?xml version="1.0" encoding="utf-8"?>', "<apex-info-list>"]
        for manifest_name, dir_name, vc, vn in infos:
            xml.append(
                '  <apex-info moduleName="%s" modulePath="/apex/%s" '
                'preinstalledModulePath="/system/apex/%s" versionCode="%d" '
                'versionName="%s" isFactory="true" isActive="true" '
                'lastUpdateMillis="0" />'
                % (xml_escape(manifest_name), xml_escape(manifest_name),
                   xml_escape(dir_name), vc, xml_escape(vn)))
        xml.append("</apex-info-list>")
        out = os.path.join(apex_root, "apex-info-list.xml")
        tmp = out + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write("\n".join(xml) + "\n")
        os.chmod(tmp, 0o644)
        os.replace(tmp, out)
    print("seeded %d apex dir(s), exposed %d, xml=%s" % (len(infos), exposed, not args.no_xml))
    return 0


if __name__ == "__main__":
    sys.exit(main())
