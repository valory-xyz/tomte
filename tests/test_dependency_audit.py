"""Tests for the `dependency-audit` GitHub action's script."""

import datetime
import importlib.util
import io
import json
import re
import shutil
import sys
import urllib.error
from pathlib import Path
from typing import Any, Dict, List

import pytest

pytest.importorskip("tomllib", reason="the action runs the script on Python 3.11+")

_SCRIPT = (
    Path(__file__).parent.parent
    / ".github"
    / "actions"
    / "dependency-audit"
    / "audit.py"
)
_SPEC = importlib.util.spec_from_file_location("dependency_audit", _SCRIPT)
audit = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(audit)

needs_uv = pytest.mark.skipif(not shutil.which("uv"), reason="needs uv")
needs_go = pytest.mark.skipif(not shutil.which("go"), reason="needs go")

_POETRY_LOCK = """\
[[package]]
name = "Shipped_Package"
version = "1.0.0"
groups = ["main", "dev"]

[[package]]
name = "devtool"
version = "1.0.0"
groups = ["dev"]

[[package]]
name = "from-git"
version = "1.0.0"
groups = ["main"]

[package.source]
type = "git"
url = "https://example.com/from-git.git"
"""

_UV_PROJECT = """\
[project]
name = "root"
version = "0"
requires-python = ">=3.11"
dependencies = ["shipped-package==1.0.0"]

[project.optional-dependencies]
serving = ["extra-package==1.0.0"]

[dependency-groups]
dev = ["devtool==1.0.0"]

[tool.uv.workspace]
members = ["member"]
"""

_UV_MEMBER = """\
[project]
name = "member"
version = "0"
requires-python = ">=3.11"
dependencies = ["member-package==1.0.0"]
"""

_UV_LOCK = """\
version = 1
requires-python = ">=3.11"

[manifest]
members = ["member", "root"]

[[package]]
name = "devtool"
version = "1.0.0"
source = { registry = "https://pypi.org/simple" }

[[package]]
name = "extra-package"
version = "1.0.0"
source = { registry = "https://pypi.org/simple" }

[[package]]
name = "member"
version = "0"
source = { virtual = "member" }
dependencies = [{ name = "member-package" }]

[[package]]
name = "member-package"
version = "1.0.0"
source = { registry = "https://pypi.org/simple" }

[[package]]
name = "root"
version = "0"
source = { virtual = "." }
dependencies = [{ name = "shipped-package" }]

[package.optional-dependencies]
serving = [{ name = "extra-package" }]

[package.dev-dependencies]
dev = [{ name = "devtool" }]

[[package]]
name = "shipped-package"
version = "1.0.0"
source = { registry = "https://pypi.org/simple" }
"""

_GO_MOD = """\
module example.com/root

go 1.22

require (
\texample.com/direct v1.0.0
\texample.com/indirect v1.0.0 // indirect
\texample.com/old v1.0.0
\texample.com/local v1.0.0
)

replace example.com/old => example.com/new v1.1.0

replace example.com/local => ../local
"""


class FakeDatabase:
    """Answers the script's queries; like GitHub, it filters by severity and exact name."""

    def __init__(self) -> None:
        self.advisories: List[Dict[str, Any]] = []
        self.looked_up: List[str] = []
        self.page_size = 100

    def add(self, package: str, severity: str = "HIGH", **fields: Any) -> None:
        self.advisories.append(
            {
                "package": package,
                "severity": severity,
                "vulnerableVersionRange": fields.get("affected", "< 2.0.0"),
                "firstPatchedVersion": {"identifier": "2.0.0"},
                "advisory": {
                    "ghsaId": fields.get("ghsa", "GHSA-test"),
                    "summary": fields.get("summary", "A flaw"),
                    "withdrawnAt": fields.get("withdrawn"),
                },
            }
        )

    def urlopen(self, request: Any, timeout: int) -> io.BytesIO:
        data = {}
        for alias, severities, package, after in re.findall(
            r'(p\d+):securityVulnerabilities\(.*?severities:\[(.*?)\].*?package:"(.*?)"(?:,after:"(\d+)")?\)',
            json.loads(request.data)["query"],
        ):
            self.looked_up.append(package)
            nodes = [
                a
                for a in self.advisories
                if a["package"] == package and a["severity"] in severities.split(",")
            ]
            end = int(after or 0) + self.page_size
            data[alias] = {
                "pageInfo": {"hasNextPage": end < len(nodes), "endCursor": str(end)},
                "nodes": nodes[int(after or 0) : end],
            }
        return io.BytesIO(json.dumps({"data": data}).encode())


@pytest.fixture(name="database")
def _database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeDatabase:
    """Run in an empty repo that has a `poetry.lock`, against a fake database."""
    database = FakeDatabase()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(audit.urllib.request, "urlopen", database.urlopen)
    monkeypatch.setattr(audit.time, "sleep", lambda _: None)
    Path("poetry.lock").write_text(_POETRY_LOCK, encoding="utf-8")
    return database


def _run(monkeypatch: pytest.MonkeyPatch, *args: str) -> int:
    monkeypatch.setattr(sys, "argv", ["audit.py", *(args or ("poetry.lock",))])
    return audit.main()


def _assert_did_not_run(monkeypatch: pytest.MonkeyPatch, *args: str) -> None:
    with pytest.raises(SystemExit) as exc_info:
        _run(monkeypatch, *args)
    assert exc_info.value.code == 2


def _allow(**fields: Any) -> None:
    today = datetime.datetime.now(datetime.timezone.utc).date()
    entry = {
        "id": "GHSA-test",
        "package": "shipped-package",
        "reason": "The vulnerable function is never called",
        "review": today.isoformat(),
        **fields,
    }
    audit.ALLOWLIST.parent.mkdir(exist_ok=True)
    audit.ALLOWLIST.write_text(
        json.dumps({"entries": [{k: v for k, v in entry.items() if v is not None}]}),
        encoding="utf-8",
    )


def test_passes_when_clean(database, monkeypatch, capsys) -> None:
    """A fixed range, a withdrawn advisory, and unchecked sources don't block."""
    database.add("shipped-package", affected="< 1.0.0")
    database.add("shipped-package", withdrawn="2026-01-01T00:00:00Z")
    assert _run(monkeypatch) == 0
    out = capsys.readouterr().out
    assert "Checking 1 production packages" in out
    assert "::warning::poetry.lock: not checked: from-git from git" in out


@pytest.mark.parametrize("severity", ["HIGH", "CRITICAL"])
def test_fails_on_high_and_critical(database, monkeypatch, capsys, severity) -> None:
    database.add("shipped-package", severity)
    assert _run(monkeypatch) == 1
    assert (
        f"::error::poetry.lock: shipped-package 1.0.0 has {severity.lower()} advisory "
        "GHSA-test: A flaw (fixed in 2.0.0)"
    ) in capsys.readouterr().out


def test_ignores_medium(database, monkeypatch) -> None:
    database.add("shipped-package", "MODERATE")
    assert _run(monkeypatch) == 0


def test_ignores_development_dependencies(database, monkeypatch) -> None:
    database.add("devtool", "CRITICAL")
    assert _run(monkeypatch) == 0


def test_looks_up_every_spelling(database, monkeypatch) -> None:
    """An advisory can spell the name with a different separator than the lock."""
    database.add("shipped.package")
    assert _run(monkeypatch) == 1


def test_reads_every_page(database, monkeypatch) -> None:
    database.page_size = 1
    database.add("shipped-package", affected="< 1.0.0")
    database.add("shipped-package")
    assert _run(monkeypatch) == 1


def test_fails_if_any_lock_fails(database, monkeypatch) -> None:
    Path("requirements.txt").write_text("clean==1.0.0\n", encoding="utf-8")
    database.add("shipped-package")
    assert _run(monkeypatch, "poetry.lock", "requirements.txt") == 1


def test_allowlisted_advisory_passes(database, monkeypatch) -> None:
    """The review date itself is still valid."""
    database.add("shipped-package")
    _allow()
    assert _run(monkeypatch) == 0


@pytest.mark.parametrize("field", ["id", "package"])
def test_allowlist_entry_covers_one_advisory_on_one_package(
    database, monkeypatch, capsys, field
) -> None:
    database.add("shipped-package")
    _allow(**{field: "other"})
    assert _run(monkeypatch) == 1
    assert "matches nothing; remove it" in capsys.readouterr().out


@pytest.mark.parametrize("field", ["id", "package", "reason", "review"])
@pytest.mark.parametrize("value", [None, " ", 1])
def test_rejects_incomplete_allowlist_entry(
    database, monkeypatch, capsys, field, value
) -> None:
    _allow(**{field: value})
    _assert_did_not_run(monkeypatch)
    assert f"no {field} in" in capsys.readouterr().out


@pytest.mark.parametrize(
    "content",
    [
        "{",
        "[]",
        "{}",
        '{"entries": ["GHSA-test"]}',
        '{"entries": [{"id": "a", "package": "b", "reason": "c", "review": "later"}]}',
    ],
)
def test_rejects_malformed_allowlist(database, monkeypatch, capsys, content) -> None:
    _allow()
    audit.ALLOWLIST.write_text(content, encoding="utf-8")
    _assert_did_not_run(monkeypatch)
    assert f"cannot read {audit.ALLOWLIST}" in capsys.readouterr().out


def test_rejects_duplicate_allowlist_entries(database, monkeypatch) -> None:
    _allow()
    entry = json.loads(audit.ALLOWLIST.read_text(encoding="utf-8"))["entries"][0]
    audit.ALLOWLIST.write_text(json.dumps({"entries": [entry] * 2}), encoding="utf-8")
    _assert_did_not_run(monkeypatch)


@pytest.mark.parametrize("matches", [True, False])
def test_fails_past_the_review_date(database, monkeypatch, capsys, matches) -> None:
    if matches:
        database.add("shipped-package")
    _allow(review="2026-01-31")
    assert _run(monkeypatch) == 1
    assert "is past its review date, 2026-01-31" in capsys.readouterr().out


@pytest.mark.parametrize(
    "reply",
    [
        urllib.error.URLError("unreachable"),
        TimeoutError("timed out"),
        b"<html>Bad gateway</html>",
        b'{"message": "Bad credentials"}',
        b'{"data": {"p0": null}, "errors": [{"message": "rate limited"}]}',
    ],
)
def test_unreadable_source_never_passes(database, monkeypatch, capsys, reply) -> None:
    def urlopen(*_: Any, **__: Any) -> io.BytesIO:
        if isinstance(reply, Exception):
            raise reply
        return io.BytesIO(reply)

    monkeypatch.setattr(audit.urllib.request, "urlopen", urlopen)
    _assert_did_not_run(monkeypatch)
    assert "cannot read the GitHub Advisory Database" in capsys.readouterr().out


def test_retries_the_source(database, monkeypatch) -> None:
    replies = [urllib.error.URLError("unreachable")]

    def urlopen(request: Any, timeout: int) -> io.BytesIO:
        if replies:
            raise replies.pop()
        return database.urlopen(request, timeout)

    monkeypatch.setattr(audit.urllib.request, "urlopen", urlopen)
    assert _run(monkeypatch) == 0


@pytest.mark.parametrize(
    "name, content",
    [
        ("poetry.lock", "[[package]\n"),
        ("poetry.lock", ""),
        ("poetry.lock", "package = 1\n"),
        ("poetry.lock", '[[package]]\nname = "old-format"\nversion = "1"\n'),
        ("poetry.lock", '[[package]]\nname = "a"\nversion = "?"\ngroups = ["main"]\n'),
        ("requirements.txt", "<<<<<<< HEAD\n"),
        pytest.param("uv.lock", "[[package]\n", marks=needs_uv),
        pytest.param("uv.lock", "version = 1\n", marks=needs_uv),
        pytest.param("go.mod", "require (\n", marks=needs_go),
        ("yarn.lock", ""),
    ],
)
def test_malformed_lock_never_passes(
    database, monkeypatch, capsys, name, content
) -> None:
    Path("pyproject.toml").write_text(_UV_PROJECT, encoding="utf-8")
    Path(name).write_text(content, encoding="utf-8")
    _assert_did_not_run(monkeypatch, name)
    assert f"cannot read {name}" in capsys.readouterr().out


def test_missing_lock_never_passes(database, monkeypatch) -> None:
    _assert_did_not_run(monkeypatch, "missing/poetry.lock")


def test_file_content_cannot_add_annotations(database, monkeypatch, capsys) -> None:
    Path("poetry.lock").write_text(
        _POETRY_LOCK.replace('"from-git"', '"a\\n::error::injected"'), encoding="utf-8"
    )
    assert _run(monkeypatch) == 0
    assert "\n::error::" not in capsys.readouterr().out


def test_requirements_pins(database, monkeypatch, capsys) -> None:
    Path("requirements.txt").write_text(
        "# comment\n"
        "Pinned[extra]==1.0.0 ; python_version > '3' \\\n"
        "    --hash=sha256:00  # via root\n"
        "local-build==1.0.0+cpu\n"
        "floating>=1.0\n"
        "wildcard==1.*\n"
        "-r other.txt\n",
        encoding="utf-8",
    )
    database.add("local-build", affected="= 1.0.0")
    assert _run(monkeypatch, "requirements.txt") == 1
    assert {"pinned", "local-build"} == {
        n.replace("_", "-").replace(".", "-") for n in database.looked_up
    }
    out = capsys.readouterr().out
    for line in ("floating>=1.0", "wildcard==1.*", "-r other.txt"):
        assert f"::warning::requirements.txt: not checked: {line}" in out


@needs_uv
def test_uv_lock(database, monkeypatch, capsys) -> None:
    """Workspace members count, the `dev` group doesn't, and extras are opt-in."""
    Path("member").mkdir()
    Path("pyproject.toml").write_text(_UV_PROJECT, encoding="utf-8")
    Path("member/pyproject.toml").write_text(_UV_MEMBER, encoding="utf-8")
    Path("uv.lock").write_text(_UV_LOCK, encoding="utf-8")
    assert _run(monkeypatch, "uv.lock") == 0
    assert {"shipped-package", "member-package"} < set(database.looked_up)
    assert not {"devtool", "extra-package"} & set(database.looked_up)
    assert "not checked: extra serving of root" in capsys.readouterr().out

    assert _run(monkeypatch, "--export-args=\n--extra=serving\n", "uv.lock") == 0
    assert "extra-package" in database.looked_up
    assert "not checked" not in capsys.readouterr().out


@needs_go
def test_go_mod(database, monkeypatch, capsys) -> None:
    Path("go.mod").write_text(_GO_MOD, encoding="utf-8")
    assert _run(monkeypatch, "go.mod") == 0
    assert database.looked_up == [
        "example.com/direct",
        "example.com/indirect",
        "example.com/new",
    ]
    assert "not checked: example.com/local from ../local" in capsys.readouterr().out


@pytest.mark.parametrize(
    "ecosystem, version, version_range, expected",
    [
        ("PIP", "2.5.0", ">= 2.0, < 2.5.1", True),
        ("PIP", "2.5.1", ">= 2.0, < 2.5.1", False),
        ("PIP", "2.5.1rc1", "< 2.5.1", True),
        ("PIP", "2.5.1+cu124", "<= 2.5.1", True),
        ("PIP", "10.0", "< 9.0", False),
        ("GO", "1.9.0", "< 1.10.0", True),
        ("GO", "1.10.0-rc.2", "< 1.10.0", True),
        ("GO", "1.10.0-rc.10", "<= 1.10.0-rc.2", False),
        ("GO", "2.0.0+incompatible", "= 2.0.0", True),
        (
            "GO",
            "0.0.0-20230101000000-abcdef123456",
            "< 0.0.0-20220101000000-abcdef123456",
            False,
        ),
    ],
)
def test_affected(ecosystem, version, version_range, expected) -> None:
    assert audit.affected(ecosystem, version, version_range) is expected
