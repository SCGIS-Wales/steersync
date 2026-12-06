"""GitLab merge request client, exercised against a fake urlopen."""

import email.message
import io
import json
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from steersync import gitlab
from steersync.config import Config, load_config
from steersync.errors import ConfigError, GitLabError
from steersync.retry import RetryBudget, RetryEvent, RetryPolicy

CENTRAL = "ssh://git@gitlab.example.com/platform/kiro-config.git"


class FakeResponse(io.BytesIO):
    def __enter__(self) -> FakeResponse:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()


class FakeOpener:
    """Record requests and answer them from a queue of payloads."""

    def __init__(self, answers: list[Any]) -> None:
        self.answers = answers
        self.requests: list[urllib.request.Request] = []

    def __call__(self, request: urllib.request.Request, timeout: int = 0) -> FakeResponse:
        del timeout
        self.requests.append(request)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return FakeResponse(json.dumps(answer).encode("utf-8") if answer is not None else b"")


@pytest.fixture
def opener(monkeypatch: pytest.MonkeyPatch) -> FakeOpener:
    fake = FakeOpener([])
    monkeypatch.setattr(urllib.request, "urlopen", fake)
    return fake


def test_resolve_client_derives_everything(config: Config) -> None:
    client = gitlab.resolve_client(config, {"GITLAB_TOKEN": "glpat-x"}, CENTRAL)
    assert client.api_url == "https://gitlab.example.com/api/v4"
    assert client.project == "platform/kiro-config"
    assert client.project_id == "platform%2Fkiro-config"
    assert client.target_branch == "main"
    assert client.token == "glpat-x"
    assert not gitlab.token_available(config, {})
    assert not gitlab.token_available(config, {"GITLAB_TOKEN": "  "})
    assert gitlab.token_available(config, {"GITLAB_TOKEN": "t"})


def test_resolve_client_honours_configuration(env: dict[str, str], tmp_path: Path) -> None:
    path = tmp_path / "c.yaml"
    path.write_text(
        "gitlab:\n  token_env: CI_JOB_TOKEN\n  api_url: https://gl.internal/api/v4/\n"
        "  project: group/sub/central\n  target_branch: master\n"
    )
    config = load_config(env=env, explicit=path)
    with pytest.raises(GitLabError, match="CI_JOB_TOKEN"):
        gitlab.resolve_client(config, {"GITLAB_TOKEN": "ignored"}, CENTRAL)
    client = gitlab.resolve_client(config, {"CI_JOB_TOKEN": "t"}, CENTRAL)
    assert client.api_url == "https://gl.internal/api/v4"
    assert client.project == "group/sub/central"
    assert client.target_branch == "master"
    override = load_config(
        env={
            **env,
            "STEERSYNC_GITLAB_API_URL": "https://other/api/v4",
            "STEERSYNC_GITLAB_PROJECT": "a/b",
        },
        explicit=path,
    )
    assert override.gitlab.api_url == "https://other/api/v4"
    assert override.gitlab.project == "a/b"


def test_resolve_client_needs_api_url_for_local_remotes(config: Config) -> None:
    with pytest.raises(ConfigError, match="api_url"):
        gitlab.resolve_client(config, {"GITLAB_TOKEN": "t"}, "/srv/git/central.git")


@pytest.mark.parametrize(
    "text",
    [
        "gitlab:\n  api_url: http://insecure/api/v4\n",
        "gitlab:\n  project: ../escape\n",
        "gitlab:\n  token_env: lower\n",
        "gitlab:\n  timeout_seconds: 1\n",
    ],
)
def test_invalid_gitlab_configuration(env: dict[str, str], tmp_path: Path, text: str) -> None:
    path = tmp_path / "c.yaml"
    path.write_text(text)
    with pytest.raises(ConfigError):
        load_config(env=env, explicit=path)


def test_ensure_merge_request_creates_once(config: Config, opener: FakeOpener) -> None:
    client = gitlab.resolve_client(config, {"GITLAB_TOKEN": "t"}, CENTRAL)
    created = {
        "iid": 7,
        "web_url": "https://gitlab.example.com/platform/kiro-config/-/merge_requests/7",
        "source_branch": "kiro-config/acme/api/dejan-abc",
        "target_branch": "main",
        "title": "kiro-config: update acme/api",
        "state": "opened",
    }
    opener.answers.extend([[], created, [created]])
    mr, was_created = gitlab.ensure_merge_request(
        client, config, source_branch="kiro-config/acme/api/dejan-abc", title="t", description="d"
    )
    assert was_created
    assert mr.iid == 7
    assert mr.url.endswith("/merge_requests/7")
    listing, post = opener.requests[:2]
    assert listing.get_method() == "GET"
    assert "state=opened" in listing.full_url
    assert "target_branch=main" in listing.full_url
    assert listing.get_header("Private-token") == "t"
    assert post.get_method() == "POST"
    assert isinstance(post.data, bytes)
    body = json.loads(post.data.decode("utf-8"))
    assert body["source_branch"] == "kiro-config/acme/api/dejan-abc"
    assert body["remove_source_branch"] is True
    assert body["labels"] == "kiro-config"
    again, was_created = gitlab.ensure_merge_request(
        client, config, source_branch="kiro-config/acme/api/dejan-abc", title="t"
    )
    assert not was_created
    assert again.iid == 7


def test_open_merge_requests_filters_and_tolerates_bad_payloads(
    config: Config, opener: FakeOpener
) -> None:
    client = gitlab.resolve_client(config, {"GITLAB_TOKEN": "t"}, CENTRAL)
    opener.answers.extend(
        [
            [
                {"iid": 1, "source_branch": "kiro-config/acme/api/a-1", "web_url": "u1"},
                {"iid": 2, "source_branch": "other", "web_url": "u2"},
                "garbage",
            ],
            {"not": "a list"},
        ]
    )
    found = gitlab.open_merge_requests(client, source_branches=["kiro-config/acme/api/a-1"])
    assert [mr.iid for mr in found] == [1]
    assert gitlab.open_merge_requests(client) == []


def test_api_errors_are_reported(config: Config, opener: FakeOpener) -> None:
    client = gitlab.resolve_client(config, {"GITLAB_TOKEN": "t"}, CENTRAL)._replace(
        policy=RetryPolicy(attempts=1, base_delay=0, max_delay=0)
    )
    opener.answers.append(
        urllib.error.HTTPError("u", 401, "Unauthorized", {}, io.BytesIO(b'{"message":"401"}'))  # type: ignore[arg-type]
    )
    with pytest.raises(GitLabError, match=r"HTTP 401.*GITLAB_TOKEN.*api scope"):
        gitlab.find_open_merge_request(client, "b")
    opener.answers.append(urllib.error.URLError("name or service not known"))
    with pytest.raises(GitLabError, match="unreachable"):
        gitlab.find_open_merge_request(client, "b")
    opener.answers.append(TimeoutError("timed out"))
    with pytest.raises(GitLabError, match="timed out"):
        gitlab.find_open_merge_request(client, "b")
    opener.answers.append(None)
    assert gitlab.open_merge_requests(client) == []
    opener.answers.append({"no": "iid"})
    with pytest.raises(GitLabError, match="did not return"):
        gitlab.create_merge_request(client, config, source_branch="b", title="t")


def test_close_merge_request_leaves_a_note_then_closes(config: Config, opener: FakeOpener) -> None:
    client = gitlab.resolve_client(config, {"GITLAB_TOKEN": "t"}, CENTRAL)
    opener.answers.extend([{"id": 1}, {"iid": 3, "state": "closed"}])
    gitlab.close_merge_request(client, 3, "Superseded by kiro-config/acme/api/jdoe-0a1b2c3d")
    note, close = opener.requests
    assert note.get_method() == "POST"
    assert note.full_url.endswith("/projects/platform%2Fkiro-config/merge_requests/3/notes")
    assert json.loads(note.data or b"") == {  # type: ignore[arg-type]
        "body": "Superseded by kiro-config/acme/api/jdoe-0a1b2c3d"
    }
    assert close.get_method() == "PUT"
    assert close.full_url.endswith("/merge_requests/3")
    assert json.loads(close.data or b"") == {"state_event": "close"}  # type: ignore[arg-type]


def test_close_merge_request_reports_refusal(config: Config) -> None:
    client, _, _ = scripted(config, [{"id": 1}, http_error(403)])
    with pytest.raises(GitLabError, match="HTTP 403"):
        gitlab.close_merge_request(client, 3, "note")


def test_invalid_json_is_reported(config: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    client = gitlab.resolve_client(config, {"GITLAB_TOKEN": "t"}, CENTRAL)
    monkeypatch.setattr(
        urllib.request, "urlopen", lambda request, timeout=0: FakeResponse(b"<html>")
    )
    with pytest.raises(GitLabError, match="invalid JSON"):
        gitlab.open_merge_requests(client)


# --- resilience -----------------------------------------------------------------------


def http_error(code: int, headers: dict[str, str] | None = None) -> urllib.error.HTTPError:
    message = email.message.Message()
    for key, value in (headers or {}).items():
        message[key] = value
    return urllib.error.HTTPError("u", code, "error", message, io.BytesIO(b'{"message": "error"}'))


class Clock:
    def __init__(self) -> None:
        self.now = 0.0
        self.slept: list[float] = []

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds

    def time(self) -> float:
        return self.now


def scripted(config: Config, answers: list[Any]) -> tuple[Any, Clock, list[RetryEvent]]:
    clock = Clock()
    events: list[RetryEvent] = []
    client = gitlab.resolve_client(
        config, {"GITLAB_TOKEN": "t"}, CENTRAL, on_retry=events.append
    )._replace(opener=FakeOpener(answers), sleep=clock.sleep, clock=clock.time)
    return client, clock, events


def test_503_twice_then_success(config: Config) -> None:
    client, clock, events = scripted(config, [http_error(503), http_error(503), []])
    assert gitlab.open_merge_requests(client) == []
    assert [e.render().split(" in ")[0] for e in events] == [
        "GitLab API GET merge_requests: GitLab 503, retry 1 of 3",
        "GitLab API GET merge_requests: GitLab 503, retry 2 of 3",
    ]
    assert len(clock.slept) == 2


def test_503_every_time_reports_attempts(config: Config) -> None:
    client, _, events = scripted(config, [http_error(503) for _ in range(4)])
    with pytest.raises(GitLabError, match=r"HTTP 503 after 4 attempts over \d+s"):
        gitlab.open_merge_requests(client)
    assert len(events) == 3


def test_429_honours_retry_after(config: Config) -> None:
    client, clock, _ = scripted(config, [http_error(429, {"Retry-After": "7"}), []])
    gitlab.open_merge_requests(client)
    assert clock.slept == [7.0]


def test_transient_404_on_reads_then_a_clear_message(config: Config) -> None:
    client, _, events = scripted(config, [http_error(404), []])
    assert gitlab.open_merge_requests(client) == []
    assert len(events) == 1
    client, _, events = scripted(config, [http_error(404) for _ in range(3)])
    with pytest.raises(GitLabError) as caught:
        gitlab.open_merge_requests(client)
    assert len(events) == 2
    message = str(caught.value)
    assert "project path" in message
    assert "api scope" in message
    assert "does not exist" in message
    disabled = config.model_copy(
        update={"gitlab": config.gitlab.model_copy(update={"retry_not_found": False})}
    )
    client, _, events = scripted(disabled, [http_error(404)])
    with pytest.raises(GitLabError):
        gitlab.open_merge_requests(client)
    assert events == []


@pytest.mark.parametrize("code", [401, 403])
def test_auth_errors_are_never_retried(config: Config, code: int) -> None:
    client, _, events = scripted(config, [http_error(code)])
    with pytest.raises(GitLabError, match=f"HTTP {code}"):
        gitlab.open_merge_requests(client)
    assert events == []


def test_500_is_retried_for_reads_only(config: Config) -> None:
    client, _, events = scripted(config, [http_error(500), []])
    gitlab.open_merge_requests(client)
    assert len(events) == 1
    client, _, events = scripted(config, [http_error(500)])
    with pytest.raises(GitLabError, match="HTTP 500"):
        gitlab.create_merge_request(client, config, source_branch="b", title="t")
    assert events == []


def test_connection_errors_are_retried(config: Config) -> None:
    client, _, events = scripted(config, [ConnectionResetError("reset"), []])
    gitlab.open_merge_requests(client)
    assert "ConnectionResetError" in events[0].reason


def test_create_is_idempotent_after_a_lost_response(config: Config) -> None:
    created = {"iid": 7, "web_url": "https://h/mr/7", "source_branch": "b", "target_branch": "main"}
    # The POST fails with 502, but the merge request was made: the retry finds it.
    client, _, events = scripted(config, [http_error(502), [created]])
    mr = gitlab.create_merge_request(client, config, source_branch="b", title="t")
    assert mr.iid == 7
    assert len(events) == 1
    # The POST fails and nothing was made: it is created on the second attempt.
    client, _, _ = scripted(config, [http_error(503), [], created])
    assert gitlab.create_merge_request(client, config, source_branch="b", title="t").iid == 7


def test_parse_retry_after() -> None:
    from datetime import UTC, datetime

    now = datetime(2026, 11, 22, 12, 0, 0, tzinfo=UTC)
    assert gitlab.parse_retry_after("12") == 12.0
    assert gitlab.parse_retry_after("Sun, 22 Nov 2026 12:00:30 GMT", now=now) == 30.0
    assert gitlab.parse_retry_after("Sun, 22 Nov 2026 11:00:00 GMT", now=now) == 0.0
    assert gitlab.parse_retry_after("soon") is None
    assert gitlab.parse_retry_after(None) is None


def test_429_without_retry_after_waits_a_minute_capped_by_policy(config: Config) -> None:
    client, clock, _ = scripted(config, [http_error(429), []])
    client = client._replace(policy=client.policy._replace(max_delay=120.0))
    gitlab.open_merge_requests(client)
    assert clock.slept == [gitlab.RATE_LIMIT_DEFAULT_DELAY]
    client, clock, _ = scripted(config, [http_error(429), []])
    client = client._replace(policy=client.policy._replace(max_delay=30.0))
    gitlab.open_merge_requests(client)
    assert clock.slept == [30.0]


def test_run_retry_budget_is_shared_and_stops_retries(config: Config) -> None:
    budget = RetryBudget(2)
    client, _, events = scripted(config, [http_error(503), []])
    client = client._replace(budget=budget)
    gitlab.open_merge_requests(client)
    assert budget.remaining == 1
    client = client._replace(opener=FakeOpener([http_error(503), http_error(503)]))
    with pytest.raises(GitLabError, match="retry budget for this run used up"):
        gitlab.open_merge_requests(client)
    assert budget.remaining == 0
    assert len(events) == 2


def test_retry_budget_also_caps_merge_request_creation(config: Config) -> None:
    client, _, _ = scripted(config, [http_error(503)])
    client = client._replace(budget=RetryBudget(0))
    with pytest.raises(GitLabError, match="retry budget for this run used up"):
        gitlab.create_merge_request(client, config, source_branch="b", title="t")


def test_resolve_client_gives_each_run_a_budget(config: Config) -> None:
    client = gitlab.resolve_client(config, {"GITLAB_TOKEN": "t"}, CENTRAL)
    assert client.budget is not None
    assert client.budget.remaining == 20
    shared = RetryBudget(5)
    assert (
        gitlab.resolve_client(config, {"GITLAB_TOKEN": "t"}, CENTRAL, budget=shared).budget
        is shared
    )


# --- the CI gate: client from CI variables, pagination, notes and labels -------------------

CI_ENV = {
    "CI_API_V4_URL": "https://gitlab.example.com/api/v4/",
    "CI_PROJECT_ID": "7",
    "CI_JOB_TOKEN": "job-token-value",
    "KIRO_GATE_REPORT_TOKEN": "report-token-value",
    "CI_MERGE_REQUEST_TARGET_BRANCH_NAME": "main",
}
MARKER = "steersync-ci:report v1"


def ci_client(config: Config, answers: list[Any], token_env: str = gitlab.JOB_TOKEN_ENV) -> Any:
    clock = Clock()
    return gitlab.client_from_ci_env(CI_ENV, token_env=token_env, config=config)._replace(
        opener=FakeOpener(answers), sleep=clock.sleep, clock=clock.time
    )


def _query(request: urllib.request.Request) -> dict[str, str]:
    import urllib.parse

    return dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(request.full_url).query))


def test_client_from_ci_env_picks_the_job_token_header(config: Config, opener: FakeOpener) -> None:
    client = gitlab.client_from_ci_env(CI_ENV)
    assert client.api_url == "https://gitlab.example.com/api/v4"
    assert client.project_id == "7"
    assert client.target_branch == "main"
    assert client.token_header == "JOB-TOKEN"
    assert client.timeout == 30
    report = gitlab.client_from_ci_env(CI_ENV, token_env="KIRO_GATE_REPORT_TOKEN", config=config)
    assert report.token_header == "PRIVATE-TOKEN"
    assert report.token == "report-token-value"
    assert report.timeout == config.gitlab.timeout_seconds
    opener.answers.append([])
    gitlab.list_notes(client, 3)
    request = opener.requests[0]
    assert request.get_header("Job-token") == "job-token-value"
    assert request.get_header("Private-token") is None
    assert request.full_url.startswith("https://gitlab.example.com/api/v4/projects/7/")


@pytest.mark.parametrize(
    ("missing", "message"),
    [("CI_JOB_TOKEN", "CI_JOB_TOKEN is not set"), ("CI_PROJECT_ID", "CI_API_V4_URL and")],
)
def test_client_from_ci_env_needs_its_variables(missing: str, message: str) -> None:
    env = {k: v for k, v in CI_ENV.items() if k != missing}
    with pytest.raises(GitLabError, match=message) as caught:
        gitlab.client_from_ci_env(env)
    assert "job-token-value" not in str(caught.value)


def test_open_merge_requests_detailed_pages_until_a_short_page(config: Config) -> None:
    full = [
        {
            "iid": n,
            "source_branch": f"b{n}",
            "author": {"username": "jdoe"},
            "web_url": f"u{n}",
            "source_project_id": 7,
        }
        for n in range(1, 101)
    ]
    tail = [{"iid": 101, "source_branch": "x", "author": None}, {"iid": "bad"}, "garbage"]
    client = ci_client(config, [full, tail])
    found = gitlab.open_merge_requests_detailed(client, "main")
    assert len(found) == 101
    assert found[0] == gitlab.MrInfo(1, "b1", "jdoe", "u1", 7)
    assert found[-1] == gitlab.MrInfo(101, "x", "", "", None)
    requests = client.opener.requests
    assert [_query(r)["page"] for r in requests] == ["1", "2"]
    assert _query(requests[0]) == {
        "state": "opened",
        "target_branch": "main",
        "per_page": "100",
        "page": "1",
    }


def test_pagination_stops_on_an_empty_page_and_at_the_cap(
    config: Config, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    page = [{"iid": n} for n in range(100)]
    client = ci_client(config, [page, []])
    assert len(gitlab.open_merge_requests_detailed(client, "main")) == 100
    monkeypatch.setattr(gitlab, "MAX_PAGES", 2)
    client = ci_client(config, [page, page])
    assert len(gitlab.open_merge_requests_detailed(client, "main")) == 200
    assert "stopped after 2 pages" in caplog.text
    assert gitlab.open_merge_requests_detailed(ci_client(config, [{"not": "a list"}]), "m") == []


def test_list_notes_and_has_marker(config: Config) -> None:
    client = ci_client(config, [[{"id": 1, "body": "hi"}, {"id": None}, {"id": 2, "body": None}]])
    assert gitlab.list_notes(client, 4) == [gitlab.Note(1, "hi"), gitlab.Note(2, "")]
    assert _query(client.opener.requests[0])["sort"] == "asc"
    assert gitlab.has_marker(f"<!--{MARKER}  -->\nbody", MARKER)
    assert not gitlab.has_marker("<!-- steersync-ci:report v2 -->", MARKER)


def test_upsert_note_creates_then_updates(config: Config) -> None:
    body = f"<!-- {MARKER} -->\nfirst"
    client = ci_client(config, [[{"id": 1, "body": "unrelated"}], {"id": 55}])
    assert gitlab.upsert_note(client, 4, body, MARKER) == 55
    post = client.opener.requests[1]
    assert post.get_method() == "POST"
    assert post.full_url.endswith("/merge_requests/4/notes")
    assert json.loads(post.data) == {"body": body}

    client = ci_client(config, [[{"id": 1, "body": "x"}, {"id": 55, "body": body}], {"id": 55}])
    assert gitlab.upsert_note(client, 4, body.replace("first", "second"), MARKER) == 55
    put = client.opener.requests[1]
    assert put.get_method() == "PUT"
    assert put.full_url.endswith("/merge_requests/4/notes/55")
    assert json.loads(put.data) == {"body": f"<!-- {MARKER} -->\nsecond"}


def test_upsert_note_never_creates_two_after_a_lost_response(config: Config) -> None:
    body = f"<!-- {MARKER} -->\nreport"
    # The POST fails with 502 but the note was made: the retry finds it and updates it.
    client = ci_client(config, [[], http_error(502), [{"id": 9, "body": body}], {"id": 9}])
    assert gitlab.upsert_note(client, 4, body, MARKER) == 9
    assert [r.get_method() for r in client.opener.requests] == ["GET", "POST", "GET", "PUT"]
    # Nothing was made: the second attempt creates it.
    client = ci_client(config, [[], http_error(503), [], {"id": 10}])
    assert gitlab.upsert_note(client, 4, body, MARKER) == 10


def test_upsert_note_failures(config: Config) -> None:
    with pytest.raises(GitLabError, match="refused with HTTP 403"):
        gitlab.upsert_note(ci_client(config, [[], http_error(403)]), 4, "b", MARKER)
    with pytest.raises(GitLabError, match="after 4 attempts"):
        gitlab.upsert_note(
            ci_client(config, [[], *(http_error(503) if i % 2 == 0 else [] for i in range(7))]),
            4,
            "b",
            MARKER,
        )
    with pytest.raises(GitLabError, match="did not return the created note"):
        gitlab.upsert_note(ci_client(config, [[], {"no": "id"}]), 4, "b", MARKER)


def test_upsert_note_reports_a_used_up_budget(config: Config) -> None:
    client = ci_client(config, [[], http_error(503), [], http_error(503)])._replace(
        budget=RetryBudget(1)
    )
    with pytest.raises(GitLabError, match="budget"):
        gitlab.upsert_note(client, 4, "b", MARKER)


def test_set_labels(config: Config) -> None:
    client = ci_client(config, [None, None])
    gitlab.set_labels(client, 4, add=["kiro-gate::passed"], remove=["kiro-gate::failed", "x"])
    request = client.opener.requests[0]
    assert request.get_method() == "PUT"
    assert request.full_url.endswith("/projects/7/merge_requests/4")
    assert json.loads(request.data) == {
        "add_labels": "kiro-gate::passed",
        "remove_labels": "kiro-gate::failed,x",
    }
    gitlab.set_labels(client, 4, remove=["y"])
    assert json.loads(client.opener.requests[1].data) == {"remove_labels": "y"}
    gitlab.set_labels(client, 4)
    assert len(client.opener.requests) == 2


# --- create_or_update_issue (the CI gate's red default branch issue) --------------------------


def test_issue_create_retried_after_a_lost_response_opens_one(config: Config) -> None:
    # Lookup: none; create: 502 (it was created anyway); lookup again: found.
    client, _, events = scripted(
        config, [[], http_error(502), [{"iid": 7}, {"iid": "x"}], {"id": 1}]
    )
    assert gitlab.create_or_update_issue(client, title="T", body="b", label="l-main-red") == 7
    methods = [r.get_method() for r in client.opener.requests]
    assert methods == ["GET", "POST", "GET"]
    assert len(events) == 1


def test_issue_lookup_skips_items_without_an_iid(config: Config) -> None:
    client, _, _ = scripted(config, [[{"iid": "x"}, "junk"], {"iid": 3}])
    assert gitlab.create_or_update_issue(client, title="T", body="b", label="l") == 3
    sent = json.loads(client.opener.requests[1].data)
    assert sent == {"title": "T", "description": "b", "labels": "l"}
    client, _, _ = scripted(config, [[{"iid": 3}], {"id": 9}])
    assert gitlab.create_or_update_issue(client, title="T", body="again", label="l") == 3
    assert client.opener.requests[1].full_url.endswith("/issues/3/notes")


def test_issue_create_refused_or_exhausted_is_a_gitlab_error(config: Config) -> None:
    client, _, _ = scripted(config, [None, http_error(403)])
    with pytest.raises(GitLabError, match="HTTP 403"):
        gitlab.create_or_update_issue(client, title="T", body="b", label="l")
    answers: list[Any] = [[]]
    for _ in range(3):
        answers += [http_error(503), []]
    client, _, _ = scripted(config, [*answers, http_error(503)])
    with pytest.raises(GitLabError, match="POST issues failed after 4 attempts"):
        gitlab.create_or_update_issue(client, title="T", body="b", label="l")
    client, _, _ = scripted(config, [[], http_error(503)])
    client = client._replace(budget=RetryBudget(0))
    with pytest.raises(GitLabError, match="retry budget for this run used up"):
        gitlab.create_or_update_issue(client, title="T", body="b", label="l")
