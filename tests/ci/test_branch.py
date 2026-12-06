"""parse_proposal_branch inverts gitops.build_branch_name for both branch forms."""

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from steersync import gitops
from steersync.ci.branch import GLOBAL_PROJECT, parse_proposal_branch, stable_template
from steersync.ci.model import Proposal
from steersync.config import BranchConfig, Config

DIGEST = "0123456789abcdef" * 4


def _config(template: str = "kiro-config/{project}/{user}-{hash}", length: int = 8) -> Config:
    return Config.model_validate({"branch": {"template": template, "hash_length": length}})


def _stable(template: str = "kiro-config/{project}/{user}") -> Config:
    """A configuration with the planned stable form, which BranchConfig does not allow yet."""
    branch = BranchConfig.model_construct(template=template, hash_length=8)
    return Config().model_copy(update={"branch": branch})


def test_the_default_hashed_form() -> None:
    config = _config()
    name = gitops.build_branch_name(config, project="group/app", user="jdoe", content_hash=DIGEST)
    assert name == "kiro-config/group/app/jdoe-01234567"
    assert parse_proposal_branch(config, name) == Proposal(
        branch=name, scope="project", project="group/app", user="jdoe", content_hash="01234567"
    )


def test_slugs_with_many_slashes_and_users_with_dashes() -> None:
    config = _config()
    name = "kiro-config/acme/platform/sub.group/my-app/j-doe-2-deadbeef"
    proposal = parse_proposal_branch(config, name)
    assert proposal is not None
    assert proposal.project == "acme/platform/sub.group/my-app"
    assert proposal.user == "j-doe-2"
    assert proposal.content_hash == "deadbeef"


def test_a_global_proposal() -> None:
    config = _config()
    name = gitops.build_branch_name(
        config, project=GLOBAL_PROJECT, user="jdoe", content_hash=DIGEST
    )
    assert parse_proposal_branch(config, name) == Proposal(
        branch=name, scope="global", project=None, user="jdoe", content_hash="01234567"
    )


def test_the_stable_form_is_accepted_beside_the_hashed_one() -> None:
    config = _config()
    assert parse_proposal_branch(config, "kiro-config/group/app/jdoe") == Proposal(
        branch="kiro-config/group/app/jdoe",
        scope="project",
        project="group/app",
        user="jdoe",
        content_hash=None,
    )
    # A user name ending in what looks like a hash reads as the hashed form first.
    hashed = parse_proposal_branch(config, "kiro-config/group/app/jdoe-0123abcd")
    assert hashed is not None
    assert (hashed.user, hashed.content_hash) == ("jdoe", "0123abcd")
    # Too short to be a hash: the stable form of user "jdoe-0123".
    stable = parse_proposal_branch(config, "kiro-config/group/app/jdoe-0123")
    assert stable is not None
    assert (stable.user, stable.content_hash) == ("jdoe-0123", None)


def test_a_template_without_hash_parses_only_the_stable_form() -> None:
    config = _stable()
    proposal = parse_proposal_branch(config, "kiro-config/global/jdoe")
    assert proposal == Proposal(
        branch="kiro-config/global/jdoe",
        scope="global",
        project=None,
        user="jdoe",
        content_hash=None,
    )


def test_a_template_missing_project_or_user_parses_nothing() -> None:
    assert parse_proposal_branch(_stable("kiro-config/{user}"), "kiro-config/jdoe") is None
    assert parse_proposal_branch(_stable("kiro-config/{project}"), "kiro-config/a/b") is None


@pytest.mark.parametrize(
    "name",
    [
        "",
        "main",
        "feature/new-thing",
        "kiro-config",
        "kiro-config/",
        "kiro-config/jdoe-0123abcd",  # no project
        "kiro-config/group/app/",  # no user
        "kiro-config/group/app/JDoe-0123abcd",  # users are lower case
        "kiro-config/group/app/jdoe-0123ABCD/x",
        "kiro-config/../app/jdoe-0123abcd",
        "kiro-config/group/./app/jdoe-0123abcd",
        "kiro-config/group//app/jdoe-0123abcd",
        "other-prefix/group/app/jdoe-0123abcd",
        "refs/heads/kiro-config/group/app/jdoe-0123abcd",
        "kiro-config/group/app/-jdoe",
        "kiro-config/group/app/jdoe-",
    ],
)
def test_other_branches_are_not_proposals(name: str) -> None:
    assert parse_proposal_branch(_config(), name) is None


def test_the_default_branch_is_never_a_proposal() -> None:
    config = Config.model_validate(
        {"remote": {"default_branch": "kiro-config/group/app/jdoe-0123abcd"}}
    )
    assert parse_proposal_branch(config, "kiro-config/group/app/jdoe-0123abcd") is None


def test_the_hash_length_comes_from_the_config() -> None:
    config = _config(length=12)
    name = gitops.build_branch_name(config, project="g/a", user="jdoe", content_hash=DIGEST)
    proposal = parse_proposal_branch(config, name)
    assert proposal is not None
    assert proposal.content_hash == DIGEST[:12]


def test_unsafe_template_literals_are_matched_as_sanitised() -> None:
    config = _config("kiro config//{project}/by {user}_{hash}")
    name = gitops.build_branch_name(config, project="g/a", user="jdoe", content_hash=DIGEST)
    assert name == "kiro-config/g/a/by-jdoe_01234567"
    proposal = parse_proposal_branch(config, name)
    assert proposal is not None
    assert (proposal.project, proposal.user, proposal.content_hash) == ("g/a", "jdoe", "01234567")


@pytest.mark.parametrize(
    ("template", "stable"),
    [
        ("kiro-config/{project}/{user}-{hash}", "kiro-config/{project}/{user}"),
        ("kiro-config/{project}/{user}/{hash}", "kiro-config/{project}/{user}"),
        ("kiro-config/{project}/{hash}{user}", "kiro-config/{project}/{user}"),
        ("{hash}-kiro/{project}/{user}", "kiro/{project}/{user}"),
        ("kiro/{hash}/{project}/{user}", "kiro/{project}/{user}"),
        ("kiro/{project}/{user}{hash}", "kiro/{project}/{user}"),
        ("kiro-config/{project}/{user}", "kiro-config/{project}/{user}"),
    ],
)
def test_stable_template(template: str, stable: str) -> None:
    assert stable_template(template) == stable


_COMPONENT = st.from_regex(r"[a-z0-9][a-z0-9._-]{0,10}[a-z0-9]|[a-z0-9]", fullmatch=True).filter(
    lambda c: ".." not in c and not c.endswith(".lock")
)
PROJECTS = st.lists(_COMPONENT, min_size=1, max_size=4).map("/".join)
USERS = st.from_regex(r"[a-z0-9]{1,8}(-[a-z0-9]{1,8}){0,3}", fullmatch=True)
DIGESTS = st.from_regex(r"[0-9a-f]{64}", fullmatch=True)
TEMPLATES = st.sampled_from(
    [
        "kiro-config/{project}/{user}-{hash}",
        "kiro-config/{project}/{user}/{hash}",
        "proposals/{project}/{hash}-{user}",
        "kiro/{user}/{project}/{hash}",
    ]
)


@settings(max_examples=300)
@given(TEMPLATES, PROJECTS, USERS, DIGESTS, st.integers(min_value=6, max_value=16))
def test_parse_inverts_build(
    template: str, project: str, user: str, digest: str, length: int
) -> None:
    config = _config(template, length)
    name = gitops.build_branch_name(config, project=project, user=user, content_hash=digest)
    proposal = parse_proposal_branch(config, name)
    assert proposal is not None
    assert proposal.branch == name
    assert proposal.user == user
    assert proposal.content_hash == digest[:length]
    if project == GLOBAL_PROJECT:
        assert (proposal.scope, proposal.project) == ("global", None)
    else:
        assert (proposal.scope, proposal.project) == ("project", project)


@settings(max_examples=200)
@given(PROJECTS, USERS)
def test_parse_inverts_the_stable_form(project: str, user: str) -> None:
    config = _stable()
    name = gitops.sanitise_ref(config.branch.template.format(project=project, user=user))
    proposal = parse_proposal_branch(config, name)
    assert proposal is not None
    assert (proposal.user, proposal.content_hash) == (user, None)
    assert proposal.project == (None if project == GLOBAL_PROJECT else project)


def test_the_stable_default_also_reads_hashed_branches_of_older_versions() -> None:
    config = Config()
    assert config.branch.stable
    stable = parse_proposal_branch(config, "kiro-config/acme/api/jdoe")
    assert stable == Proposal("kiro-config/acme/api/jdoe", "project", "acme/api", "jdoe", None)
    older = parse_proposal_branch(config, "kiro-config/acme/api/jdoe-0123abcd")
    assert older == Proposal(
        "kiro-config/acme/api/jdoe-0123abcd", "project", "acme/api", "jdoe", "0123abcd"
    )
