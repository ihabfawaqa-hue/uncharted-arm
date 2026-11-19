#!/usr/bin/env python3
"""Build identity manifest for an Uncharted ARM64 build tree (audit item 35).

  build_manifest.py write --build-dir D --game u2 --game-elf P --translator P
                          --patch-script P [--patch-script P ...] --app P --gpu-lib P --icd P
  build_manifest.py check --build-dir D --game u2 --game-elf P --gpu-lib P --icd P

`write` records SHA-256 hashes (and the resolved ICD path) into D/build_manifest.json.
`check` compares the current inputs with that file and prints warnings to stderr. It never
fails: exit status is 0 in every case, so run.sh still starts the game on a mismatch.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path


def sha256(path: str) -> str | None:
    p = Path(path)
    if not p.is_file():
        return None
    digest = hashlib.sha256()
    with p.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def icd_identity(icd: str) -> dict:
    resolved = os.path.realpath(icd) if icd else ""
    return {"path": icd, "resolved": resolved, "sha256": sha256(resolved) if resolved else None}


def current(args: argparse.Namespace) -> dict:
    return {
        "game": args.game,
        "game_elf_sha256": sha256(args.game_elf),
        "gpu_library_sha256": sha256(args.gpu_lib),
        "gpu_library_path": os.path.realpath(args.gpu_lib) if args.gpu_lib else None,
        "icd": icd_identity(args.icd),
    }


def write(args: argparse.Namespace) -> None:
    data = current(args)
    data["translator_sha256"] = sha256(args.translator)
    data["patch_scripts"] = {p: sha256(p) for p in args.patch_script}
    data["app_sha256"] = sha256(args.app)
    data["app_path"] = args.app
    out = Path(args.build_dir) / "build_manifest.json"
    out.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"manifest: {out}")


def check(args: argparse.Namespace) -> None:
    path = Path(args.build_dir) / "build_manifest.json"
    if not path.is_file():
        print("uncharted-arm: WARNING: no build_manifest.json in the build directory "
              "(built before manifests); the build identity is unverified", file=sys.stderr)
        return
    try:
        recorded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as err:
        print(f"uncharted-arm: WARNING: unreadable build manifest {path}: {err}", file=sys.stderr)
        return
    now = current(args)
    mismatches = []
    for key in ("game_elf_sha256", "gpu_library_sha256"):
        if recorded.get(key) != now.get(key):
            mismatches.append(f"{key}: built {recorded.get(key)} now {now.get(key)}")
    rec_icd = recorded.get("icd", {})
    if rec_icd.get("resolved") != now["icd"]["resolved"] or rec_icd.get("sha256") != now["icd"]["sha256"]:
        mismatches.append(f"ICD: built {rec_icd.get('resolved')} ({rec_icd.get('sha256')}) "
                          f"now {now['icd']['resolved']} ({now['icd']['sha256']})")
    if mismatches:
        print("uncharted-arm: WARNING: build manifest does not match what is about to run "
              f"({path}); the game still starts:", file=sys.stderr)
        for line in mismatches:
            print(f"  {line}", file=sys.stderr)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("mode", choices=("write", "check"))
    parser.add_argument("--build-dir", required=True)
    parser.add_argument("--game", required=True)
    parser.add_argument("--game-elf", required=True)
    parser.add_argument("--gpu-lib", default="")
    parser.add_argument("--icd", default="")
    parser.add_argument("--translator", default="")
    parser.add_argument("--patch-script", action="append", default=[])
    parser.add_argument("--app", default="")
    args = parser.parse_args()
    if args.mode == "write":
        write(args)
    else:
        check(args)


if __name__ == "__main__":
    main()
