"""Validate the complete pinned upstream Layer III input inventory.

Portable mode checks frozen input/PCM identities on four MoonBit backends.
Full mode also derives raw f32 PCM from the fixed scalar minimp3 source and
compares both native MoonBit APIs over the complete decoded extent. The
upstream .pcm fixtures are high-level s16 output, sometimes gapless-trimmed;
they are never substituted for the raw frame reference.

To audit provenance, pass --verify-upstream target/upstream/minimp3 after
checking out the commit in tests/upstream_layer3_manifest.json. All generated
outputs stay under target/upstream-layer3-validation/.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import struct
import subprocess

from pcm_compare import compare_samples, read_pcm
from validate_mpeg1 import BACKENDS, ROOT, build_native_adapter, literal, snapshot_module
from verify_environment import moon_environment, verify, verify_portable_tools


MANIFEST = ROOT / "tests/upstream_layer3_manifest.json"
CORPUS = ROOT / "tests/corpus/manifest.json"
EXTRA_DIR = ROOT / "tests/corpus/upstream_extra"
OUT = ROOT / "target/upstream-layer3-validation"
COMMIT = "ea99364f61c14656440e8d77e9c233ccf3124633"


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def pcm_hashes(samples):
    first, second = 2166136261, 0
    for value in samples:
        word, = struct.unpack("<I", struct.pack("<f", value))
        first = ((first ^ word) * 16777619) & 0xffffffff
        second = (second * 65599 + word) & 0xffffffff
    return [first, second]


def load_inventory():
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    corpus = json.loads(CORPUS.read_text(encoding="utf-8"))
    require(manifest["schema"] == 1 and manifest["upstream_commit"] == corpus["upstream_commit"] == COMMIT,
            "Upstream Layer III manifests differ from the pinned commit")
    expected_names = manifest["inventory"]
    require(len(expected_names) == 36 and len(set(expected_names)) == 36,
            "Expected exactly 36 distinct pinned Layer III inputs")
    require(all(name.endswith(".bit") and name.startswith(("l3-", "M2L3_")) for name in expected_names),
            "Layer III inventory contains an unexpected name")
    original = {}
    for case in corpus["cases"]:
        origin = case["origin"]
        if origin.startswith(f"minimp3@{COMMIT}/vectors/"):
            name = origin.rsplit("/", 1)[1]
            require(name == case["id"] + ".bit" and name not in original,
                    f"Invalid original corpus origin: {origin}")
            original[name] = case
    require(len(original) == 26, f"Expected 26 already-frozen Layer III inputs, found {len(original)}")
    extras = manifest["extras"]
    extra_names = {name + ".bit" for name in extras}
    require(len(extras) == 10 and not (set(original) & extra_names),
            "Expected 10 new Layer III inputs disjoint from the original corpus")
    require(set(expected_names) == set(original) | extra_names,
            "Pinned 36-name inventory differs from the original corpus plus new fixtures")
    require({path.name for path in EXTRA_DIR.glob("*.bit")} == extra_names,
            "Checked-in upstream_extra .bit inventory differs from manifest")
    paths = {}
    for name, case in original.items():
        path = ROOT / case["path"]
        require(path.name == name and path.is_file() and path.stat().st_size == case["bytes"]
                and sha256(path) == case["sha256"], f"Original pinned fixture changed: {name}")
        paths[name] = path
    for name, case in extras.items():
        path = EXTRA_DIR / f"{name}.bit"
        require(path.is_file() and path.stat().st_size == case["bytes"]
                and sha256(path) == case["sha256"], f"New pinned fixture changed: {name}")
        require(("raw_reference" in case) != ("strict_error" in case and "compatible_error" in case),
                f"Invalid success/rejection contract: {name}")
        paths[path.name] = path
    return manifest, paths


def verify_upstream(checkout, manifest, paths):
    checkout = checkout.resolve()
    commit = subprocess.check_output(["git", "-C", str(checkout), "rev-parse", "HEAD"], text=True).strip()
    require(commit == COMMIT, f"Upstream checkout is {commit}, expected {COMMIT}")
    dirty = subprocess.check_output(["git", "-C", str(checkout), "status", "--porcelain",
                                     "--untracked-files=no"], text=True).strip()
    require(not dirty, "Pinned upstream tracked files have local modifications")
    directory = checkout / "vectors"
    present = {path.name for path in directory.glob("*.bit")
               if path.name.startswith(("l3-", "M2L3_"))}
    require(present == set(manifest["inventory"]), "Pinned upstream Layer III inventory differs")
    for name, path in paths.items():
        source = directory / name
        require(source.read_bytes() == path.read_bytes(), f"Pinned upstream bytes differ: {name}")
    for name, case in manifest["extras"].items():
        pcm = directory / f"{name}.pcm"
        expected = case["upstream_pcm_bytes"]
        require(pcm.is_file() == (expected is not None), f"Unexpected upstream PCM presence: {name}")
        if expected is not None:
            require(pcm.stat().st_size == expected, f"Unexpected upstream PCM size: {name}")
    return str(checkout)


def run(command, *, timeout=90, env=None):
    command = [str(part) for part in command]
    result = subprocess.run(command, cwd=ROOT, env=env or moon_environment(),
                            capture_output=True, text=True, encoding="utf-8",
                            errors="replace", timeout=timeout)
    require(result.returncode == 0,
            f"Command failed ({result.returncode}): {' '.join(command)}\n{result.stdout}\n{result.stderr}")
    return result


def candidate(executable, input_path, output):
    env = {**moon_environment(), "MP3_VALIDATION_INPUT": str(input_path),
           "MP3_VALIDATION_OUTPUT": str(output)}
    return subprocess.run([str(executable)], cwd=ROOT, env=env, capture_output=True,
                          text=True, encoding="utf-8", errors="replace", timeout=90)


def full_reference(manifest):
    reference = OUT / ("reference-frames.exe" if os.name == "nt" else "reference-frames")
    run(["gcc", "-std=c99", "-O2", "-ffp-contract=off", "-DMINIMP3_NO_SIMD",
         ROOT / "tools/reference_frames.c", "-lm", "-o", reference])
    strict = build_native_adapter(api="decode_all", output_root=OUT / "strict")
    compatible = build_native_adapter(api="decode_all", output_root=OUT / "compatible",
                                      template=ROOT / "tools/native_decode/frames.mbt.in")
    policy = json.loads((ROOT / "tests/reference_policy.json").read_text(encoding="utf-8"))["f32"]
    results = []
    for name, case in manifest["extras"].items():
        input_path = EXTRA_DIR / f"{name}.bit"
        strict_pcm = OUT / f"{name}-strict.pcm"
        compatible_pcm = OUT / f"{name}-compatible.pcm"
        strict_result = candidate(strict, input_path, strict_pcm)
        compatible_result = candidate(compatible, input_path, compatible_pcm)
        if "raw_reference" not in case:
            for mode, result, output in (("strict", strict_result, strict_pcm),
                                         ("compatible", compatible_result, compatible_pcm)):
                require(result.returncode == 2 and result.stdout.strip() == case[f"{mode}_error"]
                        and not result.stderr.strip() and output.stat().st_size == 0,
                        f"Unexpected {mode} rejection: {name}: {result.stdout} {result.stderr}")
            results.append({"id": name, "status": "expected_rejection", "strict": case["strict_error"],
                            "compatible": case["compatible_error"],
                            "upstream_parity": "not_claimed"})
            print(f"PASS {name}: strict and compatible expected rejection", flush=True)
            continue
        expected = case["raw_reference"]
        reference_pcm = OUT / f"{name}-reference.pcm"
        reference_meta = OUT / f"{name}-reference.json"
        run([reference, input_path, reference_pcm, reference_meta])
        meta = json.loads(reference_meta.read_text(encoding="utf-8"))
        frames = meta["frames"]
        samples = read_pcm(reference_pcm, "f32le")
        require(sha256(reference_pcm) == expected["sha256"]
                and len(samples) == meta["sample_count"] == expected["sample_count"]
                and len(frames) == expected["frame_count"]
                and frames[0]["source_offset"] == expected["first_offset"]
                and frames[-1]["source_offset"] == expected["last_offset"]
                and all(frame["sample_rate"] == expected["sample_rate"]
                        and frame["channels"] == expected["channels"] for frame in frames)
                and pcm_hashes(samples) == expected["pcm_hashes"],
                f"Pinned scalar minimp3 raw reference changed: {name}")
        require(strict_result.returncode == compatible_result.returncode == 0
                and not strict_result.stderr.strip() and not compatible_result.stderr.strip(),
                f"Native MoonBit did not decode {name}: {strict_result.stdout} {compatible_result.stdout}")
        require(strict_result.stdout.strip() ==
                f"{expected['sample_rate']} {expected['channels']} {expected['sample_count']}",
                f"Strict metadata differs: {name}")
        actual_frames, recoveries = [], []
        for line in compatible_result.stdout.splitlines():
            if line.startswith("FRAME "):
                offset, rate, channels, count = map(int, line.split()[1:])
                actual_frames.append({"source_offset": offset, "sample_rate": rate,
                                      "channels": channels, "sample_count": count})
            elif line.startswith("RECOVERY "):
                recoveries.append(line.removeprefix("RECOVERY "))
            else:
                raise RuntimeError(f"Unexpected compatible output for {name}: {line}")
        require(actual_frames == frames and not recoveries,
                f"Compatible frame metadata/recoveries differ from scalar minimp3: {name}")
        comparisons = {}
        for mode, output in (("strict", strict_pcm), ("compatible", compatible_pcm)):
            actual = read_pcm(output, "f32le")
            comparison = compare_samples(samples, actual, **policy)
            require(comparison["passed"] and sha256(output) == expected["sha256"],
                    f"{mode} full raw f32 PCM differs: {name}: {comparison}")
            comparisons[mode] = comparison
        results.append({"id": name, "status": "raw_f32_parity", "sample_count": len(samples),
                        "frames": len(frames), "reference_sha256": expected["sha256"],
                        "upstream_s16_samples": (case["upstream_pcm_bytes"] // 2
                                                 if case["upstream_pcm_bytes"] is not None else None),
                        "strict": comparisons["strict"], "compatible": comparisons["compatible"]})
        print(f"PASS {name}: full raw f32 PCM and {len(frames)} frame records", flush=True)
    return results


MOON_HELPERS = r'''
///|
fn upstream_extra_pcm_hashes(samples : Array[Float]) -> (UInt, UInt) {
  let mut first = 2166136261U
  let mut second = 0U
  for value in samples {
    let word = value.reinterpret_as_uint()
    first = (first ^ word) * 16777619U
    second = second * 65599U + word
  }
  (first, second)
}

///|
fn upstream_extra_success(
  data : Bytes,
  sample_rate : Int,
  channels : Int,
  sample_count : Int,
  frame_count : Int,
  first_offset : Int64,
  last_offset : Int64,
  first_hash : UInt,
  second_hash : UInt,
) -> Unit raise {
  let strict = decode_all(data)
  assert_eq(strict.sample_rate, sample_rate)
  assert_eq(strict.channels, channels)
  assert_eq(strict.samples.length(), sample_count)
  let compatible = decode_frames(data, mode=Compatible)
  assert_eq(compatible.frames.length(), frame_count)
  assert_eq(compatible.recoveries.length(), 0)
  let collected : Array[Float] = []
  let mut last = -1L
  for i = 0; i < compatible.frames.length(); i = i + 1 {
    let frame = compatible.frames[i]
    assert_eq(frame.sample_rate, sample_rate)
    assert_eq(frame.channels, channels)
    assert_eq(frame.samples.length(), sample_count / frame_count)
    assert_true(frame.source_offset > last)
    if i == 0 { assert_eq(frame.source_offset, first_offset) }
    if i == frame_count - 1 { assert_eq(frame.source_offset, last_offset) }
    last = frame.source_offset
    for sample in frame.samples { collected.push(sample) }
  }
  assert_eq(collected, strict.samples)
  let (first, second) = upstream_extra_pcm_hashes(collected)
  assert_eq(first, first_hash)
  assert_eq(second, second_hash)
}
'''


def generate_backend_suite(manifest):
    workspace = snapshot_module(output_root=OUT)
    lines = [(ROOT / "tools/upstream_layer3_check.mbt.in").read_text(encoding="utf-8"),
             (ROOT / "tools/compatible_robustness_check.mbt.in").read_text(encoding="utf-8"),
             MOON_HELPERS]
    for name, case in manifest["extras"].items():
        data = (EXTRA_DIR / f"{name}.bit").read_bytes()
        lines += [f'///|\ntest "pinned upstream Layer III {name}" {{',
                  f'  let data = robustness_bytes({literal(data)})']
        if "raw_reference" in case:
            reference = case["raw_reference"]
            args = (reference["sample_rate"], reference["channels"], reference["sample_count"],
                    reference["frame_count"], f'{reference["first_offset"]}L',
                    f'{reference["last_offset"]}L', f'{reference["pcm_hashes"][0]}U',
                    f'{reference["pcm_hashes"][1]}U')
            lines.append("  upstream_extra_success(data, " + ", ".join(map(str, args)) + ")")
        else:
            lines += ['  match (try? decode_all(data)) {',
                      f'    Err(error) => assert_eq(error.to_string(), {json.dumps(case["strict_error"])})',
                      '    Ok(_) => fail("strict mode unexpectedly accepted rejected fixture")',
                      '  }',
                      '  match (try? decode_frames(data, mode=Compatible)) {',
                      f'    Err(error) => assert_eq(error.to_string(), {json.dumps(case["compatible_error"])})',
                      '    Ok(_) => fail("compatible mode unexpectedly accepted rejected fixture")',
                      '  }',
                      '  for chunks in [[1], [17, 113, 4096], [8192], [7, 1, 65536]] {',
                      '    robustness_same(data, chunks)',
                      '  }']
        lines.append('}')
    (workspace / "integration_wbtest.mbt").write_text("\n\n".join(lines) + "\n", encoding="utf-8")
    return workspace


def test_backends(manifest, backends, timeout):
    workspace = generate_backend_suite(manifest)
    results = []
    for backend in backends:
        command = ["moon", "-C", str(workspace), "test", "--target", backend,
                   "--release", "--deny-warn", "--target-dir", str(OUT / backend)]
        print("+ " + " ".join(command), flush=True)
        result = subprocess.run(command, cwd=ROOT, env=moon_environment(), capture_output=True,
                                text=True, encoding="utf-8", errors="replace", timeout=timeout)
        output = result.stdout + result.stderr
        (OUT / f"{backend}.log").write_text(output, encoding="utf-8")
        totals = re.findall(r"Total tests: (\d+), passed: (\d+), failed: (\d+)", output)
        require(result.returncode == 0 and totals == [("10", "10", "0")],
                f"{backend} Layer III extra suite failed:\n{output}")
        results.append({"backend": backend, "passed": 10, "failed": 0})
        print(f"PASS {backend}: 10 pinned upstream Layer III extras", flush=True)
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--portable-tools", action="store_true",
                        help="Hosted mode: verify pinned MoonBit tools and fixtures, then run four backends without C/FFmpeg")
    parser.add_argument("--verify-upstream", type=Path,
                        help="Read-only identity check against a clean checkout of the exact pinned minimp3 commit")
    parser.add_argument("--backends", nargs="+", choices=BACKENDS, default=list(BACKENDS))
    parser.add_argument("--timeout", type=int, default=600, help="Seconds allowed per backend")
    args = parser.parse_args()
    require(args.timeout > 0, "--timeout must be positive")
    environment = verify_portable_tools() if args.portable_tools else verify()
    manifest, paths = load_inventory()
    upstream = verify_upstream(args.verify_upstream, manifest, paths) if args.verify_upstream else None
    OUT.mkdir(parents=True, exist_ok=True)
    report = {"status": "running", "mode": "portable" if args.portable_tools else "full",
              "scope": "36 pinned upstream Layer III .bit inputs; 26 existing corpus, 10 extras; not all upstream test modes or ISO certification",
              "upstream_commit": COMMIT, "upstream_checkout_verified": upstream,
              "environment": environment, "input_count": len(paths),
              "extra_count": len(manifest["extras"]), "reference_results": [], "backends": []}
    path = OUT / "results.json"
    path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    try:
        if not args.portable_tools:
            report["reference_results"] = full_reference(manifest)
            path.write_text(json.dumps(report, indent=2, allow_nan=False) + "\n", encoding="utf-8")
        report["backends"] = test_backends(manifest, args.backends, args.timeout)
        report["status"] = "passed"
    except Exception as error:
        report["status"] = "failed"
        report["failure"] = str(error)
        raise
    finally:
        path.write_text(json.dumps(report, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    print(f"Upstream Layer III extras exercised: {len(manifest['extras'])}/10; "
          f"pinned input identities: {len(paths)}/36; "
          f"backends {args.backends}", flush=True)


if __name__ == "__main__":
    main()
