#!/usr/bin/env python3
"""Read-only install/rollback planner and verified copy of this one component.

Does not stop HA, write to the live config, copy .storage, or deploy software.
"""
import argparse
import hashlib
import json
from pathlib import Path
import re
import shutil
import stat
import sys


def require(value, error):
    if not value:
        raise ValueError(error)


def no_links(path):
    path = path.absolute()
    for p in (*reversed(path.parents), path):
        require(not p.is_symlink(), f"Refusing symlink: {p}")
    return path.resolve()


def digest(path):
    result = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024*1024), b""):
            result.update(chunk)
    return result.hexdigest()


def inspect(root):
    root = no_links(root)
    require(root.is_dir(), f"Missing component directory: {root}")
    manifest = root / "manifest.json"
    require(not manifest.is_symlink() and manifest.is_file(),
            "Missing regular manifest.json")
    m = json.loads(manifest.read_text(encoding="utf8"))
    require(m.get("domain") == "terncy" and isinstance(m.get("version"), str)
            and m["version"], "Not a versioned terncy component directory")
    files = {}
    for p in sorted(root.rglob("*")):
        st = p.lstat()
        require(not stat.S_ISLNK(st.st_mode), "Component contains symlink; review manually")
        if stat.S_ISDIR(st.st_mode):
            continue
        require(stat.S_ISREG(st.st_mode), "Component contains a non-regular file")
        files[str(p.relative_to(root))] = digest(p)
    def tree_hash(items):
        return hashlib.sha256(json.dumps(items, sort_keys=True, ensure_ascii=True,
                                        separators=(",", ":")).encode("ascii")).hexdigest()
    code_files = {p: h for p, h in files.items() if not (
        "__pycache__" in Path(p).parts[:-1] and p.endswith(".pyc")
    )}
    return {"version": m["version"], "sha256": tree_hash(files),
            "code_sha256": tree_hash(code_files), "files": len(files)}


def live_component(config):
    config = no_links(config)
    require((config / "configuration.yaml").is_file(), "Not a confirmed HA config folder")
    return no_links(config / "custom_components/terncy")


def outside(a, b):
    require(not a.is_relative_to(b) and not b.is_relative_to(a), "Paths overlap")


def describe(label, item):
    print(f"{label}: version={item['version']} files={item['files']} sha256={item['sha256']}")


def checked_bundle(root):
    root = no_links(root)
    metadata = no_links(root / "backup-manifest.json")
    data = json.loads(metadata.read_text(encoding="utf8"))
    require(data.get("schema") == 1, "Unexpected backup manifest")
    for name in ("previous", "candidate"):
        require(inspect(root/name) == data[name], f"Bundle {name} verification failed")
    return data


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(required=True, dest="command")
    for command in ("fingerprint", "plan", "prepare", "rollback-plan"):
        p = sub.add_parser(command)
        if command == "fingerprint":
            p.add_argument("directory", type=Path)
            continue
        p.add_argument("--config", required=True, type=Path)
        if command in ("plan", "prepare"):
            p.add_argument("--source", required=True, type=Path)
            p.add_argument("--expect-source", required=True, metavar="TREE_SHA256")
        if command in ("prepare", "rollback-plan"):
            p.add_argument("--bundle", required=True, type=Path)
    args = parser.parse_args()
    if args.command == "fingerprint":
        describe("component", inspect(args.directory))
        return
    live = live_component(args.config)
    previous = inspect(live)
    describe("current", previous)
    if args.command == "rollback-plan":
        outside(no_links(args.bundle), no_links(args.config))
        data = checked_bundle(args.bundle)
        describe("restore exact copy", data["previous"])
        require(previous["code_sha256"] in (data["previous"]["code_sha256"], data["candidate"]["code_sha256"]),
                "Live source differs from both recorded copies; review before rollback")
        print("READ ONLY: no files changed; see the rollback instructions.")
        return
    require(previous["version"] == "1.0.60", "Expected the installed 1.0.60 baseline")
    source = no_links(args.source)
    outside(source, no_links(args.config))
    incoming = inspect(source)
    require(re.fullmatch("[a-fA-F0-9]{64}", args.expect_source) and
            incoming["sha256"] == args.expect_source.lower(), "Candidate tree digest mismatch")
    describe("candidate", incoming)
    if args.command == "plan":
        print("READ ONLY: replace only custom_components/terncy; do not reinstall the config entry.")
        return
    dest = no_links(args.bundle)
    outside(dest, no_links(args.config))
    outside(dest, source)
    require(dest.parent.is_dir() and not dest.exists(), "Choose a new bundle path with existing parent")
    dest.mkdir(mode=0o700)
    for name, directory, expected in (("previous", live, previous), ("candidate", source, incoming)):
        shutil.copytree(directory, dest/name, symlinks=True)
        require(inspect(dest/name) == expected, f"{name} changed while copying; bundle is incomplete")
    manifest = {"schema": 1, "previous": previous, "candidate": incoming}
    (dest/"backup-manifest.json").write_text(json.dumps(manifest, indent=2)+"\n", encoding="utf8")
    require(checked_bundle(dest) == manifest, "Bundle final verification failed")
    print(f"Verified: {dest}. Production directory unchanged.")


if __name__ == "__main__":
    try:
        main()
    except (OSError, KeyError, ValueError, TypeError) as exc:
        sys.exit("STOP: " + str(exc))
