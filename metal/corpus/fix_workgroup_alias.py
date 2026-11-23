#!/usr/bin/env python3
"""Rewrite SPIR-V so SPIRV-Cross emits threadgroup declarations for U2 Workgroup blocks.

Root cause: U2 compute shaders declare Workgroup variables as explicit-layout
Block structs (WorkgroupMemoryExplicitLayoutKHR, decorated Aliased). SPIRV-Cross
treats a Block-decorated Workgroup struct as an interface block and never emits
the `threadgroup` declaration, so the MSL body references an undeclared
shared_mem_* identifier and xcrun metal fails.

Fix: for every struct that is only ever used as the pointee of Workgroup
pointers, drop its Block decoration, and drop the member Offset and the ArrayStride
decoration of the array member when that array is used only by that struct (the
validator rejects explicit-layout decorations on Workgroup storage without Block). The element
types, access chains and Aliased decorations are unchanged, so the access
pattern is identical; the stride becomes the natural one for the element type.

Usage: python3 -I fix_workgroup_alias.py in.spv out.spv
Requires spirv-dis and spirv-as (PATH or /usr/local/bin).
"""
import os
import re
import shutil
import subprocess
import sys
import tempfile

TOKEN = re.compile(r"%[\w.\-]+")


def tool(name):
    return shutil.which(name) or os.path.join("/usr/local/bin", name)


def rewrite(lines):
    wg_pointee = set()
    struct_defs = {}
    array_defs = {}
    non_wg_uses = {}   # id -> count of references outside Workgroup pointer defs
    all_refs = {}      # id -> list of line indices referencing it
    for i, line in enumerate(lines):
        for tok in TOKEN.findall(line):
            all_refs.setdefault(tok, []).append(i)
        m = re.match(r"\s*(%\S+) = OpTypePointer Workgroup (%\S+)\s*$", line)
        if m:
            wg_pointee.add(m.group(2))
            continue
        m = re.match(r"\s*(%\S+) = OpTypeStruct\b", line)
        if m:
            struct_defs[m.group(1)] = i
        m = re.match(r"\s*(%\S+) = OpTypeArray\b", line)
        if m:
            array_defs[m.group(1)] = i
        m = re.match(r"\s*(%\S+) = OpTypePointer (\w+) (%\S+)\s*$", line)
        if m and m.group(2) != "Workgroup":
            non_wg_uses[m.group(3)] = non_wg_uses.get(m.group(3), 0) + 1

    wrappers = {s for s in wg_pointee if s in struct_defs and non_wg_uses.get(s, 0) == 0}
    # A wrapper must not be embedded in another struct either.
    for s in list(wrappers):
        for i, line in enumerate(lines):
            if re.match(r"\s*%\S+ = OpTypeStruct\b", line) and i != struct_defs[s] and s in TOKEN.findall(line):
                wrappers.discard(s)
                break

    drop_arrays = set()
    for s in wrappers:
        members = TOKEN.findall(lines[struct_defs[s]].split("OpTypeStruct", 1)[1])
        for arr in members:
            if arr not in array_defs:
                continue
            # Used only by its own definition, its decoration, and wrapper structs.
            ok = True
            for ref in all_refs.get(arr, []):
                line = lines[ref]
                if ref == array_defs[arr]:
                    continue
                if re.match(r"\s*OpDecorate %\S+ ArrayStride", line):
                    continue
                if ref in {struct_defs[w] for w in wrappers}:
                    continue
                ok = False
                break
            if ok:
                drop_arrays.add(arr)

    out = []
    dropped = {"Block": 0, "ArrayStride": 0, "Offset": 0}
    wrapper_lines = {struct_defs[w] for w in wrappers}
    for line in lines:
        if re.match(r"\s*OpDecorate (%\S+) Block\s*$", line):
            target = re.match(r"\s*OpDecorate (%\S+) Block", line).group(1)
            if target in wrappers:
                dropped["Block"] += 1
                continue
        m = re.match(r"\s*OpMemberDecorate (%\S+) \d+ Offset \d+\s*$", line)
        if m and m.group(1) in wrappers:
            dropped["Offset"] += 1
            continue
        m = re.match(r"\s*OpDecorate (%\S+) ArrayStride \d+\s*$", line)
        if m and m.group(1) in drop_arrays:
            dropped["ArrayStride"] += 1
            continue
        out.append(line)
    return out, dropped, sorted(wrappers)


def spirv_env(lines):
    for line in lines[:8]:
        m = re.match(r"; Version: (\d+)\.(\d+)", line)
        if m:
            return "spv%s.%s" % (m.group(1), m.group(2))
    return "spv1.6"


def main():
    if len(sys.argv) != 3:
        sys.exit("usage: fix_workgroup_alias.py in.spv out.spv")
    src, dst = sys.argv[1], sys.argv[2]
    with tempfile.TemporaryDirectory() as td:
        dis_in = os.path.join(td, "in.dis")
        dis_out = os.path.join(td, "out.dis")
        subprocess.run([tool("spirv-dis"), src, "-o", dis_in], check=True)
        with open(dis_in) as f:
            lines = f.read().splitlines()
        new, dropped, wrappers = rewrite(lines)
        with open(dis_out, "w") as f:
            f.write("\n".join(new) + "\n")
        subprocess.run([tool("spirv-as"), "--target-env", spirv_env(lines), dis_out, "-o", dst], check=True)
    print("workgroup_wrappers=%d block_removed=%d offset_removed=%d arraystride_removed=%d" % (
        len(wrappers), dropped["Block"], dropped["Offset"], dropped["ArrayStride"]), file=sys.stderr)


if __name__ == "__main__":
    main()
