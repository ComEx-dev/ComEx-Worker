#!/usr/bin/env python3
"""Verify the pinned ComEx-Conductor contract for ComEx-Worker.

Always checks the pin manifest, worker constants and consumer docs. When
--contract-dir or --artifact is supplied (or a sibling checkout exists), also
verifies the artifact/checksums and OpenAPI version. A git checkout at the
pinned tag must have HEAD equal to the pinned commit.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
PIN_PATH = ROOT / "docs" / "contracts" / "pin.json"
REQUIRED_CONTRACT_FILES = {
    "README.md",
    "openapi.yaml",
    "authentication-contract.md",
    "database-contract.md",
    "endpoint-catalog.md",
    "enrollment-contract.md",
    "error-contract.md",
    "heartbeat-contract.md",
    "worker-runtime-contract.md",
}
SEMVER = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+$")
COMMIT = re.compile(r"^[0-9a-f]{40}$")
DIGEST = re.compile(r"^[0-9a-f]{64}$")


class PinError(RuntimeError):
    pass


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_pin(path: Path = PIN_PATH) -> dict[str, Any]:
    pin = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(pin, dict):
        raise PinError("pin.json must contain an object")
    return pin


def parse_checksums(pin: dict[str, Any]) -> dict[str, str]:
    entries = pin["contract_checksums"]
    if not isinstance(entries, list):
        raise PinError("contract_checksums must be a list of 'digest  filename' strings")
    parsed: dict[str, str] = {}
    for item in entries:
        parts = str(item).split(None, 1)
        if len(parts) != 2 or not DIGEST.fullmatch(parts[0]):
            raise PinError(f"invalid checksum entry: {item!r}")
        digest, name = parts
        if name in parsed:
            raise PinError(f"duplicate checksum entry for {name}")
        parsed[name] = digest
    return parsed


def verify_structural(pin: dict[str, Any]) -> None:
    required = {
        "contract",
        "version",
        "repository",
        "tag",
        "commit",
        "release_asset",
        "release_asset_sha256",
        "contract_checksums",
        "min_worker_version",
    }
    missing = required - set(pin)
    if missing:
        raise PinError(f"pin missing fields: {sorted(missing)}")
    version = pin["version"]
    if not isinstance(version, str) or not SEMVER.fullmatch(version):
        raise PinError(f"invalid contract version: {version!r}")
    if pin["tag"] != f"contracts-v{version}":
        raise PinError(f"tag {pin['tag']!r} does not match version {version!r}")
    if not COMMIT.fullmatch(str(pin["commit"])):
        raise PinError("commit must be a full 40-character lowercase SHA")
    if not DIGEST.fullmatch(str(pin["release_asset_sha256"])):
        raise PinError("release_asset_sha256 must be 64 lowercase hex characters")
    checks = parse_checksums(pin)
    if set(checks) != REQUIRED_CONTRACT_FILES:
        raise PinError("contract_checksums must cover exactly the published contract files")
    if not SEMVER.fullmatch(str(pin["min_worker_version"])):
        raise PinError("min_worker_version must be SemVer")
    src = ROOT / "src"
    if str(src) not in sys.path:
        sys.path.insert(0, str(src))
    from comex_worker.core.constants import CONTRACT_VERSION

    if version != CONTRACT_VERSION:
        raise PinError(f"worker CONTRACT_VERSION {CONTRACT_VERSION!r} != pin {version!r}")
    readme = (ROOT / "docs" / "contracts" / "README.md").read_text(encoding="utf-8")
    compat = (ROOT / "docs" / "contracts" / "consumer-compatibility.md").read_text(encoding="utf-8")
    for name, text in (("README.md", readme), ("consumer-compatibility.md", compat)):
        if version not in text or pin["tag"] not in text:
            raise PinError(f"{name} does not record contract {version} / {pin['tag']}")
        if str(pin["min_worker_version"]) not in text:
            raise PinError(f"{name} does not record min worker version {pin['min_worker_version']}")


def verify_contract_tree(contract_dir: Path, pin: dict[str, Any]) -> None:
    contract_dir = Path(contract_dir)
    if not contract_dir.is_dir():
        raise PinError(f"contract directory not found: {contract_dir}")
    for name, digest in parse_checksums(pin).items():
        path = contract_dir / name
        if not path.is_file():
            raise PinError(f"missing contract file: {name}")
        actual = sha256_file(path)
        if actual != digest:
            raise PinError(f"checksum mismatch for {name}: {actual} != {digest}")
    sums = contract_dir / "SHA256SUMS"
    if sums.is_file():
        parsed = {}
        for line in sums.read_text(encoding="utf-8").splitlines():
            if line.strip():
                digest, name = line.split(None, 1)
                parsed[name.strip()] = digest
        if parsed != parse_checksums(pin):
            raise PinError("contract SHA256SUMS does not match pin checksums")
    openapi = yaml.safe_load((contract_dir / "openapi.yaml").read_text(encoding="utf-8"))
    if (
        openapi.get("openapi") != "3.0.3"
        or openapi.get("info", {}).get("version") != pin["version"]
    ):
        raise PinError("OpenAPI version does not match the pinned contract")
    repo = contract_dir.parent
    if (repo / ".git").exists():
        git = shutil.which("git")
        if git is None:
            raise PinError("git is required to verify a contract checkout")
        try:
            head = subprocess.run(  # noqa: S603
                [git, "-C", str(repo), "rev-parse", "HEAD"],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
        except Exception as exc:
            raise PinError(f"cannot read contract checkout commit: {exc}") from exc
        if head != pin["commit"]:
            raise PinError(f"contract checkout HEAD {head} != pinned commit {pin['commit']}")


def verify_artifact(path: Path, pin: dict[str, Any]) -> None:
    path = Path(path)
    if not path.is_file():
        raise PinError(f"contract artifact not found: {path}")
    actual = sha256_file(path)
    if actual != pin["release_asset_sha256"]:
        raise PinError(f"artifact checksum mismatch: {actual} != {pin['release_asset_sha256']}")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with tarfile.open(path, "r:gz") as archive:
            archive.extractall(root, filter="data")
        contract_dir = root / "contracts"
        if not contract_dir.is_dir():
            raise PinError("artifact does not contain contracts/")
        verify_contract_tree(contract_dir, pin)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--pin", type=Path, default=PIN_PATH)
    parser.add_argument("--contract-dir", type=Path, default=None)
    parser.add_argument("--artifact", type=Path, default=None)
    parser.add_argument("--require-contract", action="store_true")
    args = parser.parse_args(argv)
    try:
        pin = load_pin(args.pin)
        verify_structural(pin)
        if args.artifact:
            verify_artifact(args.artifact, pin)
            print(f"contract pin ok: {pin['tag']} artifact={args.artifact}")
            return 0
        contract_dir = args.contract_dir
        if contract_dir is None:
            sibling = ROOT.parent / "ComEx-Conductor" / "docs" / "contracts"
            if sibling.is_dir():
                contract_dir = sibling
        if contract_dir is not None:
            verify_contract_tree(contract_dir, pin)
            print(f"contract pin ok: {pin['tag']} dir={contract_dir}")
            return 0
        if args.require_contract:
            raise PinError("contract artifact/directory required but not provided")
        print(f"contract pin structural check ok: {pin['tag']} (artifact not supplied)")
        return 0
    except PinError as exc:
        print(f"contract pin FAILED: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
