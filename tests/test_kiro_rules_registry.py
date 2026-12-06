"""mcp-registry-mode: servers a Kiro MCP registry would hide."""

from steersync import kiro_rules, rule_docs

MCP = {
    "mcpServers": {
        "docs": {"command": "docs-mcp"},
        "search": {"type": "registry"},
        "remote": {"url": "https://mcp.corp.example.com/sse", "type": "http"},
    }
}


def registry_issues(data: object) -> list[kiro_rules.Issue]:
    return [
        i for i in kiro_rules.mcp_issues(data, registry_mode=True) if i.rule == "mcp-registry-mode"
    ]


def test_off_by_default() -> None:
    assert kiro_rules.mcp_issues(MCP) == []


def test_flags_every_server_not_declared_registry() -> None:
    issues = registry_issues(MCP)
    assert [i.severity for i in issues] == ["info", "info"]
    assert [i.message.split(":")[0] for i in issues] == ["mcpServers.docs", "mcpServers.remote"]
    assert issues[0].message == (
        "mcpServers.docs: on machines governed by a Kiro MCP registry only servers declared "
        '{"type": "registry"} run; this one will be hidden'
    )


def test_registry_entries_and_odd_shapes_pass() -> None:
    assert registry_issues({"mcpServers": {"a": {"type": "registry"}}}) == []
    assert registry_issues({"mcpServers": {"a": "not an object"}}) == []
    assert registry_issues({"mcpServers": []}) == []
    assert registry_issues([]) == []


def test_other_rules_still_run_in_registry_mode() -> None:
    data = {"mcpServers": {"a": {"command": "x", "env": {"API_TOKEN": "literal"}}}}
    rules = {i.rule for i in kiro_rules.mcp_issues(data, registry_mode=True)}
    assert rules == {"mcp-literal-secret", "mcp-registry-mode"}


def test_documented() -> None:
    doc = rule_docs.rule_doc("mcp-registry-mode")
    assert doc is not None
    assert doc.severity == "info"
