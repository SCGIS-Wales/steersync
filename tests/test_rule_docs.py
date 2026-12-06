"""Every lint rule id the source can emit has an entry in the explain catalogue."""

import ast
import re
from pathlib import Path

import pytest

from steersync import errors, rule_docs
from steersync.config import FixConfig
from steersync.fixes.registry import ALL_FIXERS

SRC = Path(rule_docs.__file__).parent
# The rule modules (task B2): every LintFinding, Issue, Hit, Finding and Problem is built here.
RULE_SOURCES = [
    *(SRC / name for name in ("lint.py", "kiro_rules.py", "fm_rules.py", "kn_rules.py")),
    *(SRC / name for name in ("practices.py", "hooks.py", "refs.py")),
    *sorted((SRC / "fixes").glob("*.py")),
]
# Constructor -> position of the rule id argument.
RULE_ARG = {"LintFinding": 1, "Finding": 1, "Issue": 0, "Hit": 0, "Problem": 0}
RULE_ID_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)+-?$")


def _name(func: ast.expr) -> str | None:
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _rule_arg(call: ast.Call) -> ast.expr | None:
    for keyword in call.keywords:
        if keyword.arg == "rule":
            return keyword.value
    position = RULE_ARG[_name(call.func) or ""]
    return call.args[position] if len(call.args) > position else None


def _literal_ids(node: ast.expr) -> tuple[set[str], set[str]]:
    """(exact ids, prefixes of f-string ids) a rule argument can produce."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return {node.value}, set()
    if isinstance(node, ast.JoinedStr):
        head = node.values[0] if node.values else None
        if isinstance(head, ast.Constant) and isinstance(head.value, str):
            return set(), {head.value}
        pytest.fail(f"an f-string rule id must start with a literal prefix: {ast.unparse(node)}")
    if isinstance(node, ast.IfExp):
        a_ids, a_prefixes = _literal_ids(node.body)
        b_ids, b_prefixes = _literal_ids(node.orelse)
        return a_ids | b_ids, a_prefixes | b_prefixes
    if isinstance(node, ast.Name):
        pytest.fail(f"a rule id held in a variable cannot be checked: {ast.unparse(node)}")
    return set(), set()  # passed through from another finding (h.rule, issue.rule, ...)


def emitted_rules() -> tuple[set[str], set[str]]:
    ids: set[str] = set()
    prefixes: set[str] = set()
    for path in RULE_SOURCES:
        for node in ast.walk(ast.parse(path.read_text("utf-8"))):
            if isinstance(node, ast.Call) and _name(node.func) in RULE_ARG:
                arg = _rule_arg(node)
                if arg is None:
                    continue
                found, starts = _literal_ids(arg)
                ids |= found
                prefixes |= starts
    return ids, prefixes


def test_scan_finds_the_rule_modules_ids() -> None:
    ids, prefixes = emitted_rules()
    # Spot checks across every module, so a broken scan cannot pass silently.
    assert {"fm-yaml", "mcp-literal-secret", "kn-stale", "steering-globs-key"} <= ids
    assert {"ref-unresolved", "hook-trigger", "skill-name", "mcp-registry-mode"} <= ids
    assert prefixes == {"forbidden-", "markdown-"}
    assert len(ids) > 90


def test_every_emitted_rule_id_is_documented() -> None:
    ids, prefixes = emitted_rules()
    missing = sorted(i for i in ids if rule_docs.rule_doc(i) is None)
    assert missing == [], f"add these rule ids to steersync/rule_docs.py: {missing}"
    assert prefixes <= set(rule_docs.PREFIX_RULES)


def test_catalogue_has_no_stale_entries() -> None:
    ids, prefixes = emitted_rules()
    assert set(rule_docs.RULES) - ids == set()
    assert set(rule_docs.PREFIX_RULES) == prefixes


@pytest.mark.parametrize("doc", list(rule_docs.RULES.values()), ids=lambda d: d.id)
def test_entries_are_complete(doc: rule_docs.RuleDoc) -> None:
    assert RULE_ID_RE.match(doc.id)
    assert doc.severity in {"error", "warning", "info"}
    for text in (doc.summary, doc.rationale, doc.bad, doc.good):
        assert text.strip()
    assert doc.summary.endswith(".")
    for fix_id in doc.fixes:
        assert rule_docs.fix_doc(fix_id) is not None, fix_id


def test_markdown_fix_map_names_real_fixers() -> None:
    fixers = {f.rule_id for f in ALL_FIXERS}
    assert set(rule_docs.MARKDOWN_FIXES.values()) <= fixers
    assert all(re.fullmatch(r"MD\d{3}", md) for md in rule_docs.MARKDOWN_FIXES)


def test_every_fixer_is_explained() -> None:
    linked = {fix for doc in rule_docs.RULES.values() for fix in doc.fixes}
    linked |= set(rule_docs.MARKDOWN_FIXES.values())
    # file-eol and json-format repair formatting no rule reports; explain takes their ids.
    assert {f.rule_id for f in ALL_FIXERS} - linked == {"file-eol", "json-format"}
    assert all(rule_docs.fix_doc(f.rule_id) is not None for f in ALL_FIXERS)


def test_prefix_lookup() -> None:
    doc = rule_docs.rule_doc("markdown-md009")
    assert doc is not None
    assert doc.id == "markdown-md009"
    assert doc.fixes == ("md-trailing-space",)
    other = rule_docs.rule_doc("markdown-MD013")
    assert other is not None
    assert other.fixes == ()
    secret = rule_docs.rule_doc("forbidden-aws-access-key")
    assert secret is not None
    assert secret.severity == "error"
    assert rule_docs.rule_doc("forbidden-") is None
    assert rule_docs.rule_doc("nope") is None


def test_fix_doc_follows_configuration() -> None:
    assert rule_docs.fix_doc("fm-key-case") == rule_docs.FixDoc(
        "fm-key-case", "safe", "spell fileMatchPattern the way Kiro reads it"
    )
    moved = rule_docs.fix_doc("fm-key-case", FixConfig(extend_unsafe_fixes=("fm-key-case",)))
    assert moved is not None
    assert moved.safety == "unsafe"
    assert rule_docs.fix_doc("fm-yaml") is None


def test_exit_codes_cover_the_error_classes() -> None:
    codes = {
        cls.exit_code
        for cls in vars(errors).values()
        if isinstance(cls, type) and issubclass(cls, errors.SteersyncError)
    }
    assert codes <= set(rule_docs.EXIT_CODES)
    assert {0, 10, 11, 130} <= set(rule_docs.EXIT_CODES)
    assert rule_docs.exit_code_doc("4") == rule_docs.EXIT_CODES[4]
    assert rule_docs.exit_code_doc("42") is None
    assert rule_docs.exit_code_doc("x4") is None


def test_all_ids_and_suggestions() -> None:
    ids = rule_docs.all_ids()
    assert "fm-yaml" in ids
    assert "forbidden-*" in ids
    assert "json-format" in ids
    assert ids.count("fm-filematch-comma") == 1  # a rule and a fix of the same name
    assert ids[-1] == "130"
    assert rule_docs.suggestions("fm-yamll") == ["fm-yaml"]
    assert rule_docs.suggestions("zzzzzz") == []
