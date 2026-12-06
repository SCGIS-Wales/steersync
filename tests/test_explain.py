"""steersync explain: rules, prefixes, fixes, exit codes, --list, --json, unknown ids."""

import json

from click.testing import CliRunner

from steersync.cli_explain import explain


def run(*args: str) -> tuple[int, str, str]:
    result = CliRunner().invoke(explain, list(args))
    return result.exit_code, result.stdout, result.stderr


def test_explains_a_rule_with_examples_and_fixes() -> None:
    code, out, _ = run("fm-inclusion")
    assert code == 0
    assert out.startswith("fm-inclusion (error)\n")
    assert "Bad:\n  ---\n  inclusion: Always" in out
    assert "Good:" in out
    assert "fm-inclusion-case (safe): inclusion in its exact case" in out
    assert "fm-inclusion-typo (unsafe)" in out


def test_rule_without_a_fix_says_so() -> None:
    code, out, _ = run("mcp-literal-secret")
    assert code == 0
    assert "lint --fix does not repair this; edit the file." in out


def test_rule_json() -> None:
    code, out, _ = run("fm-filematch-comma", "--json")
    assert code == 0
    data = json.loads(out)
    assert data["kind"] == "rule"
    assert data["id"] == "fm-filematch-comma"
    assert data["severity"] == "error"
    assert data["fixes"] == [
        {
            "id": "fm-filematch-comma",
            "safety": "unsafe",
            "summary": "split a comma separated fileMatchPattern into a list (activates the file)",
        }
    ]


def test_prefix_rules() -> None:
    code, out, _ = run("markdown-MD047")
    assert code == 0
    assert out.startswith("markdown-MD047 (warning)")
    assert "md-final-newline (safe)" in out
    code, out, _ = run("forbidden-gitlab-token")
    assert code == 0
    assert "stops a push" in out


def test_fix_ids() -> None:
    code, out, _ = run("md-ol-prefix")
    assert code == 0
    assert out.splitlines()[0] == "md-ol-prefix (fix, unsafe)"
    assert "steersync lint --fix --unsafe-fixes" in out
    code, out, _ = run("json-format")
    assert "Apply with: steersync lint --fix\n" in out
    code, out, _ = run("json-format", "--json")
    assert json.loads(out) == {
        "kind": "fix",
        "id": "json-format",
        "safety": "safe",
        "summary": "reindent JSON with a final newline",
    }


def test_exit_codes() -> None:
    code, out, _ = run("9")
    assert code == 0
    assert out.splitlines()[0] == "exit code 9 (gitlab-error)"
    assert "Next: set GITLAB_TOKEN" in out
    code, out, _ = run("0")
    assert "Next:" not in out
    code, out, _ = run("11", "--json")
    data = json.loads(out)
    assert data["kind"] == "exit-code"
    assert data["code"] == 11
    assert data["name"] == "fix-failed"


def test_list() -> None:
    code, out, _ = run("--list")
    assert code == 0
    lines = out.splitlines()
    assert "fm-yaml" in lines
    assert "markdown-*" in lines
    assert "130" in lines
    assert run()[1] == out  # no argument lists too
    code, out, _ = run("--list", "--json")
    assert json.loads(out) == lines


def test_unknown_id_exits_2_with_suggestions() -> None:
    code, out, err = run("fm-inclusionn")
    assert code == 2
    assert out == ""
    assert "unknown rule id: fm-inclusionn; run steersync explain --list" in err
    assert "did you mean: fm-inclusion" in err
    code, _, err = run("totally-unrelated-thing")
    assert code == 2
    assert "did you mean" not in err
    code, _, err = run("77")
    assert code == 2
