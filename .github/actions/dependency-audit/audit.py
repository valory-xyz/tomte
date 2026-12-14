# /// script
# requires-python = ">=3.11"
# dependencies = ["packaging==26.0"]
# ///
"""Fail on high or critical advisories in the production dependencies of a lock file.

Advisories come from the GitHub Advisory Database. Accepted ones are listed, with a
reason and a review date, in `.supply-chain/ghsa-allowlist.json`.

Exit codes: 0, nothing blocks. 1, an advisory or an expired entry blocks. 2, the audit
could not run, so the result is unknown.
"""

from __future__ import annotations

import argparse
import datetime
import http.client
import json
import operator
import os
import shlex
import subprocess
import sys
import time
import tomllib
import urllib.request
from pathlib import Path
from typing import Any, Dict, Iterator, List, NoReturn, Set, Tuple

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from packaging.version import Version

ALLOWLIST = Path(".supply-chain/ghsa-allowlist.json")
API = "https://api.github.com/graphql"
ATTEMPTS = 4
BATCH = 100
OPERATORS = {
    "<": operator.lt,
    "<=": operator.le,
    ">": operator.gt,
    ">=": operator.ge,
    "=": operator.eq,
}
# What reading an untrusted file of the wrong shape can raise.
MALFORMED = (OSError, ValueError, KeyError, TypeError, AttributeError)

Packages = Set[Tuple[str, str]]


def annotate(level: str, message: str) -> None:
    """Print a GitHub annotation; escaping keeps file content from adding its own."""
    for char, escaped in (("%", "%25"), ("\r", "%0D"), ("\n", "%0A")):
        message = message.replace(char, escaped)
    print(f"::{level}::{message}")


def abort(message: str) -> NoReturn:
    """Stop because the audit has no reliable result."""
    annotate("error", f"Dependency audit did not run: {message}")
    sys.exit(2)


def run(command: List[str]) -> str:
    """Return the command's output."""
    result = subprocess.run(
        command,
        capture_output=True,
        text=True,
        env={**os.environ, "GOTOOLCHAIN": "local"},
    )
    if result.returncode:
        raise ValueError(result.stderr.strip())
    return result.stdout


def read_requirements(text: str) -> Tuple[Packages, Set[str]]:
    """Return the pinned packages, and the lines that don't pin a release."""
    packages, unchecked = set(), set()
    for line in text.replace("\\\n", " ").splitlines():
        line = f" {line}".split(" #")[0].split(" --hash")[0].strip()
        if not line:
            continue
        if line.startswith("-"):
            unchecked.add(line)
            continue
        requirement = Requirement(line)
        pins = [s.version for s in requirement.specifier if s.operator == "=="]
        if pins and not pins[0].endswith(".*"):
            packages.add((canonicalize_name(requirement.name), pins[0]))
        else:
            unchecked.add(line)
    return packages, unchecked


def read_uv(path: Path, export_args: str) -> Tuple[Packages, Set[str]]:
    """Export every workspace member's dependencies, without dependency groups."""
    command = ["uv", "export", "--project", str(path.parent), "--no-config", "--frozen"]
    command += ["--all-packages", "--no-default-groups", "--no-emit-local"]
    command += ["--no-hashes", "--no-annotate", "--no-header", "--quiet"]
    packages, unchecked = set(), set()
    for extra_args in export_args.splitlines() or [""]:
        found, skipped = read_requirements(run(command + shlex.split(extra_args)))
        packages |= found
        unchecked |= skipped
    if not export_args:
        for package in tomllib.loads(path.read_text(encoding="utf-8"))["package"]:
            if {"editable", "virtual"} & package["source"].keys():
                extras = package.get("optional-dependencies", {})
                unchecked |= {f"extra {e} of {package['name']}" for e in extras}
    return packages, unchecked


def read_poetry(path: Path) -> Tuple[Packages, Set[str]]:
    """Return the main group, which includes every extra."""
    packages, unchecked = set(), set()
    for package in tomllib.loads(path.read_text(encoding="utf-8"))["package"]:
        if "groups" not in package:
            raise ValueError("no dependency groups; lock again with Poetry 2")
        source = package.get("source", {}).get("type")
        if "main" not in package["groups"] or source in ("directory", "file"):
            continue
        if source in ("git", "url"):
            unchecked.add(f"{package['name']} from {source}")
        else:
            packages.add((canonicalize_name(package["name"]), package["version"]))
    return packages, unchecked


def read_go(path: Path) -> Tuple[Packages, Set[str]]:
    """Return the required modules, after replacements."""
    module = json.loads(run(["go", "mod", "edit", "-json", str(path)]))
    replaced = {
        (r["Old"]["Path"], r["Old"].get("Version")): r["New"]
        for r in module.get("Replace") or []
    }
    packages, unchecked = set(), set()
    for required in module.get("Require") or []:
        name, version = required["Path"], required["Version"]
        new = replaced.get((name, version)) or replaced.get((name, None)) or required
        if "Version" in new:
            packages.add((new["Path"], new["Version"].removeprefix("v")))
        else:
            unchecked.add(f"{name} from {new['Path']}")
    return packages, unchecked


def read_lock(path: Path, export_args: str) -> Tuple[str, Packages]:
    """Return the ecosystem and the production packages of a lock file."""
    ecosystem = "PIP"
    try:
        if path.name == "uv.lock":
            packages, unchecked = read_uv(path, export_args)
        elif path.name == "poetry.lock":
            packages, unchecked = read_poetry(path)
        elif path.name == "go.mod":
            ecosystem = "GO"
            packages, unchecked = read_go(path)
        elif path.suffix == ".txt":
            packages, unchecked = read_requirements(path.read_text(encoding="utf-8"))
        else:
            raise ValueError("unsupported lock file")
        for _, version in packages:
            version_key(ecosystem, version)
    except MALFORMED as exc:
        abort(f"cannot read {path}: {exc!r}")
    for item in sorted(unchecked):
        annotate("warning", f"{path}: not checked: {item}")
    print(f"Checking {len(packages)} production packages from {path}")
    return ecosystem, packages


def read_allowlist() -> Dict[Tuple[str, str], Dict[str, Any]]:
    """Return the entries by advisory and package, with `review` as a date."""
    allowed: Dict[Tuple[str, str], Dict[str, Any]] = {}
    if not ALLOWLIST.exists():
        return allowed
    try:
        for entry in json.loads(ALLOWLIST.read_text(encoding="utf-8"))["entries"]:
            for field in ("id", "package", "reason", "review"):
                if not isinstance(entry.get(field), str) or not entry[field].strip():
                    raise ValueError(f"no {field} in {entry}")
            entry["review"] = datetime.date.fromisoformat(entry["review"])
            key = (entry["id"], entry["package"])
            if key in allowed:
                raise ValueError(f"two entries for {key}")
            allowed[key] = entry
    except MALFORMED as exc:
        abort(f"cannot read {ALLOWLIST}: {exc!r}")
    return allowed


def query(graphql: str) -> Dict[str, Any]:
    """Query the GitHub API, and stop the audit if it gives no complete answer."""
    request = urllib.request.Request(
        API,
        data=json.dumps({"query": graphql}).encode(),
        headers={"Authorization": f"Bearer {os.environ.get('GITHUB_TOKEN', '')}"},
    )
    for attempt in range(ATTEMPTS):
        if attempt:
            time.sleep(5 * 2**attempt)
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                reply = json.load(response)
            if reply.get("data") and not reply.get("errors"):
                return reply["data"]
            problem = reply.get("errors") or reply
        except (OSError, ValueError, http.client.HTTPException) as exc:
            problem = exc
    abort(f"cannot read the GitHub Advisory Database: {problem}")


def advisories(ecosystem: str, names: Set[str]) -> Iterator[Tuple[str, Dict[str, Any]]]:
    """Yield each high or critical advisory on the packages, with the package name.

    The database matches a Python name only as the advisory spells it, so
    `jaraco-context` is also looked up as `jaraco_context` and `jaraco.context`.
    """
    separators = "-_." if ecosystem == "PIP" else "-"
    spellings = {name.replace("-", s): name for name in names for s in separators}
    todo = [(spelling, "") for spelling in sorted(spellings)]
    while todo:
        batch, todo = todo[:BATCH], todo[BATCH:]
        fields = "".join(
            f"p{i}:securityVulnerabilities(ecosystem:{ecosystem},"
            f"severities:[HIGH,CRITICAL],first:100,package:{json.dumps(spelling)}{after})"
            "{pageInfo{hasNextPage endCursor}nodes{severity vulnerableVersionRange "
            "firstPatchedVersion{identifier}advisory{ghsaId summary withdrawnAt}}}"
            for i, (spelling, after) in enumerate(batch)
        )
        data = query(f"{{{fields}}}")
        for i, (spelling, _) in enumerate(batch):
            page = data[f"p{i}"]
            for node in page["nodes"]:
                if not node["advisory"]["withdrawnAt"]:
                    yield spellings[spelling], node
            if page["pageInfo"]["hasNextPage"]:
                cursor = json.dumps(page["pageInfo"]["endCursor"])
                todo.append((spelling, f",after:{cursor}"))


def version_key(ecosystem: str, version: str) -> Any:
    """Return a sortable version, without the build or local part."""
    version = version.split("+")[0]
    if ecosystem == "PIP":
        return Version(version)
    core, _, pre = version.partition("-")
    numbers = [int(part) for part in core.split(".")]
    # A release sorts after its prereleases, and a number before text.
    labels = [(0, int(p), "") if p.isdigit() else (1, 0, p) for p in pre.split(".")]
    return numbers + [0] * (3 - len(numbers)), labels if pre else [(2, 0, "")]


def affected(ecosystem: str, version: str, version_range: str) -> bool:
    """Return whether a version is in a range such as `>= 2.0, < 2.5.1`."""
    return all(
        OPERATORS[sign](version_key(ecosystem, version), version_key(ecosystem, bound))
        for sign, bound in (part.split() for part in version_range.split(","))
    )


def main() -> int:
    """Audit the lock files, and return the exit code."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("locks", nargs="+", type=Path, metavar="LOCK")
    parser.add_argument("--export-args", default="", help="`uv export` arguments")
    args = parser.parse_args()

    allowed = read_allowlist()
    blocked, matched = False, set()
    for path in args.locks:
        ecosystem, packages = read_lock(path, args.export_args)
        for name, node in advisories(ecosystem, {name for name, _ in packages}):
            try:
                version_range = node["vulnerableVersionRange"]
                versions = sorted(
                    v
                    for n, v in packages
                    if n == name and affected(ecosystem, v, version_range)
                )
            except MALFORMED as exc:
                abort(f"cannot compare {name} with advisory {node}: {exc!r}")
            if not versions:
                continue
            advisory = node["advisory"]
            key = (advisory["ghsaId"], name)
            if key in allowed:
                matched.add(key)
                continue
            blocked = True
            fix = (node["firstPatchedVersion"] or {}).get("identifier", "no release")
            annotate(
                "error",
                f"{path}: {name} {', '.join(versions)} has {node['severity'].lower()} "
                f"advisory {key[0]}: {advisory['summary']} (fixed in {fix})",
            )
    for key, entry in allowed.items():
        label = f"{ALLOWLIST}: {key[0]} for {key[1]}"
        if entry["review"] < datetime.datetime.now(datetime.timezone.utc).date():
            blocked = True
            annotate("error", f"{label} is past its review date, {entry['review']}")
        if key not in matched:
            annotate("warning", f"{label} matches nothing; remove it")
    if blocked:
        print(
            "Upgrade each package. If you can't, add or renew an entry with a reason "
            f"and a review date in {ALLOWLIST}."
        )
        return 1
    print(f"No blocking advisories; {len(matched)} on the allowlist.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
