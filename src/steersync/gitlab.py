"""Merge requests on the central repository through the GitLab REST API.

Everything here is optional: GitLab push options already open a merge request
when a proposal branch is pushed. The API is used to report the merge request
URL, to open one when the server did not accept push options, and to list the
open proposals of a project so a developer sees unmerged work before adding
more. Only the standard library is used, the token comes from an environment
variable named in configuration, and it never reaches a log line.
"""

import email.utils
import json
import logging
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, NamedTuple

from steersync.config import Config, remote_host
from steersync.errors import ConfigError, GitLabError
from steersync.gitops import project_path_from_url
from steersync.retry import (
    BUDGET_USED_UP,
    RetryBudget,
    RetryDecision,
    RetryEvent,
    RetryExhaustedError,
    RetryPolicy,
    call_with_retry,
)

log = logging.getLogger(__name__)

USER_AGENT = "steersync"
# GitLab's guidance when a 429 comes without Retry-After: wait a minute.
RATE_LIMIT_DEFAULT_DELAY = 60.0


Opener = Callable[..., Any]


def _log_retry(event: RetryEvent) -> None:
    log.warning("%s", event.render())


class GitLabClient(NamedTuple):
    """Resolved connection details for the central repository's GitLab project.

    The transport pieces (opener, sleep, clock, retry observer) are fields so tests and the
    fleet UI can supply their own.
    """

    api_url: str
    project: str
    token: str
    target_branch: str
    timeout: int
    token_env: str = "GITLAB_TOKEN"  # noqa: S105 - the variable name, not a token
    policy: RetryPolicy = RetryPolicy(attempts=4, base_delay=1.0, max_delay=30.0)
    retry_statuses: frozenset[int] = frozenset({429, 502, 503, 504})
    retry_not_found: bool = True
    opener: Opener | None = None  # urllib.request.urlopen, looked up at call time
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.monotonic
    on_retry: Callable[[RetryEvent], None] = _log_retry
    budget: RetryBudget | None = None  # shared by every call of one run
    # "JOB-TOKEN" for a CI job token (CI_JOB_TOKEN), "PRIVATE-TOKEN" for any other token.
    token_header: str = "PRIVATE-TOKEN"  # noqa: S105 - a header name, not a token

    @property
    def project_id(self) -> str:
        return urllib.parse.quote(self.project, safe="")


class MergeRequest(NamedTuple):
    iid: int
    url: str
    source_branch: str
    target_branch: str
    title: str
    state: str


def token_available(config: Config, env: Mapping[str, str]) -> bool:
    """True when the configured token variable is set and not empty."""
    return bool(env.get(config.gitlab.token_env, "").strip())


def resolve_client(
    config: Config,
    env: Mapping[str, str],
    remote_url: str,
    *,
    on_retry: Callable[[RetryEvent], None] | None = None,
    budget: RetryBudget | None = None,
) -> GitLabClient:
    """Build the API client from configuration, environment and the central remote URL.

    ``budget`` caps the retries of the whole run; a fresh one is made when none is given.
    """
    token = env.get(config.gitlab.token_env, "").strip()
    if not token:
        msg = (
            f"no GitLab token: export {config.gitlab.token_env} with the api scope "
            "(the variable name is configurable with gitlab.token_env)"
        )
        raise GitLabError(msg)
    api_url = config.gitlab.api_url
    if not api_url:
        host = remote_host(remote_url)
        if not host:
            msg = "gitlab.api_url must be set when remote.url is a local path"
            raise ConfigError(msg)
        api_url = f"https://{host}/api/v4"
    project = config.gitlab.project or project_path_from_url(remote_url)
    target = config.gitlab.target_branch or config.remote.default_branch
    settings = config.gitlab
    return GitLabClient(
        api_url,
        project,
        token,
        target,
        settings.timeout_seconds,
        token_env=settings.token_env,
        policy=RetryPolicy(
            attempts=settings.retries + 1,
            base_delay=settings.retry_backoff_seconds,
            max_delay=settings.retry_max_backoff_seconds,
        ),
        retry_statuses=frozenset(settings.retry_statuses),
        retry_not_found=settings.retry_not_found,
        on_retry=on_retry or _log_retry,
        budget=budget if budget is not None else RetryBudget(),
    )


class HttpAttemptError(Exception):
    """One failed API attempt: an HTTP status, or ``None`` for a transport failure."""

    def __init__(self, status: int | None, detail: str, retry_after: float | None = None) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail
        self.retry_after = retry_after


def parse_retry_after(value: str | None, *, now: datetime | None = None) -> float | None:
    """Seconds to wait from a ``Retry-After`` header (delta seconds or an HTTP date)."""
    if not value:
        return None
    text = value.strip()
    if text.isdigit():
        return float(text)
    try:
        when = email.utils.parsedate_to_datetime(text)
    except TypeError, ValueError:
        return None
    current = now or datetime.now(UTC)
    return max(0.0, (when - current).total_seconds())


def _send(
    client: GitLabClient,
    method: str,
    path: str,
    *,
    query: Mapping[str, str] | None = None,
    body: Mapping[str, Any] | None = None,
) -> Any:  # noqa: ANN401 - JSON payloads are untyped by nature
    """One API call; failures raise :class:`HttpAttemptError`."""
    url = f"{client.api_url}/projects/{client.project_id}/{path.lstrip('/')}"
    if query:
        url = f"{url}?{urllib.parse.urlencode(query)}"
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(  # noqa: S310 # nosec B310 - https only, see config
        url,
        data=data,
        method=method,
        headers={
            client.token_header: client.token,
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
            **({"Content-Type": "application/json"} if data is not None else {}),
        },
    )
    try:
        opener = client.opener or urllib.request.urlopen
        with opener(request, timeout=client.timeout) as response:
            payload = response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        try:
            detail = exc.read().decode("utf-8", errors="replace")[:500]
        finally:
            exc.close()
        retry_after = parse_retry_after(exc.headers.get("Retry-After") if exc.headers else None)
        raise HttpAttemptError(exc.code, detail or str(exc.reason), retry_after) from exc
    except urllib.error.URLError as exc:
        raise HttpAttemptError(None, f"unreachable: {exc.reason}") from exc
    except (TimeoutError, ConnectionError) as exc:
        raise HttpAttemptError(None, f"{type(exc).__name__}: {exc}") from exc
    if not payload:
        return None
    try:
        return json.loads(payload)
    except json.JSONDecodeError as exc:
        msg = f"GitLab API {method} {path} returned invalid JSON"
        raise GitLabError(msg) from exc


def _retry_rule(
    client: GitLabClient, method: str
) -> Callable[[BaseException, int], RetryDecision | None]:
    """Which failures to retry for ``method`` (see the resilience table in the docs)."""

    def decide(exc: BaseException, attempt: int) -> RetryDecision | None:
        del attempt
        if not isinstance(exc, HttpAttemptError):
            return None
        status = exc.status
        if status is None:
            return RetryDecision(exc.detail)
        if status in client.retry_statuses:
            delay = exc.retry_after
            if delay is None and status == 429:
                delay = RATE_LIMIT_DEFAULT_DELAY
            return RetryDecision(f"GitLab {status}", delay=delay)
        if status == 500 and method == "GET":
            return RetryDecision("GitLab 500")
        if status == 404 and method == "GET" and client.retry_not_found:
            return RetryDecision("GitLab 404", max_attempts=3)
        return None

    return decide


def _as_error(client: GitLabClient, method: str, path: str, failure: HttpAttemptError) -> str:
    what = f"GitLab API {method} {path}"
    if failure.status in {401, 403}:
        return (
            f"{what} was refused with HTTP {failure.status}: check that "
            f"{client.token_env} holds a token with the api scope and access to "
            f"{client.project} ({failure.detail})"
        )
    if failure.status == 404:
        return (
            f"{what} answered HTTP 404. Either the project path {client.project!r} is wrong "
            f"(set gitlab.project), the token in {client.token_env} lacks the api scope or "
            "access to the project, or the object does not exist"
        )
    if failure.status is None:
        return f"{what} failed: {failure.detail}"
    return f"{what} failed with HTTP {failure.status}: {failure.detail}"


def _request(
    client: GitLabClient,
    method: str,
    path: str,
    *,
    query: Mapping[str, str] | None = None,
    body: Mapping[str, Any] | None = None,
) -> Any:  # noqa: ANN401 - JSON payloads are untyped by nature
    """An API call with the retry policy for ``method``; failures raise GitLabError."""
    try:
        return call_with_retry(
            lambda: _send(client, method, path, query=query, body=body),
            client.policy,
            operation=f"GitLab API {method} {path}",
            should_retry=_retry_rule(client, method),
            on_retry=client.on_retry,
            sleep=client.sleep,
            clock=client.clock,
            budget=client.budget,
        )
    except RetryExhaustedError as exc:
        last = exc.last
        status = (
            f"HTTP {last.status}"
            if isinstance(last, HttpAttemptError) and last.status
            else str(last)
        )
        msg = (
            f"GitLab API {method} {path} failed with {status} after {exc.attempts} "
            f"attempts over {exc.elapsed:.0f}s"
        )
        if isinstance(last, HttpAttemptError) and last.status == 404:
            msg = _as_error(client, method, path, last) + f" ({exc.attempts} attempts)"
        if exc.budget_exhausted:
            msg = f"{msg}; {BUDGET_USED_UP}"
        raise GitLabError(msg) from exc
    except HttpAttemptError as exc:
        raise GitLabError(_as_error(client, method, path, exc)) from exc


def _merge_request(item: Mapping[str, Any]) -> MergeRequest:
    return MergeRequest(
        int(item["iid"]),
        str(item.get("web_url", "")),
        str(item.get("source_branch", "")),
        str(item.get("target_branch", "")),
        str(item.get("title", "")),
        str(item.get("state", "")),
    )


def open_merge_requests(
    client: GitLabClient, *, source_branches: Sequence[str] | None = None
) -> list[MergeRequest]:
    """Return the open merge requests, optionally only those from ``source_branches``."""
    payload = _request(
        client,
        "GET",
        "merge_requests",
        query={"state": "opened", "target_branch": client.target_branch, "per_page": "100"},
    )
    if not isinstance(payload, list):
        return []
    found = [_merge_request(item) for item in payload if isinstance(item, Mapping)]
    if source_branches is not None:
        wanted = set(source_branches)
        found = [mr for mr in found if mr.source_branch in wanted]
    return found


def find_open_merge_request(client: GitLabClient, source_branch: str) -> MergeRequest | None:
    """Return the open merge request for ``source_branch``, if there is one."""
    found = open_merge_requests(client, source_branches=[source_branch])
    return found[0] if found else None


def create_merge_request(
    client: GitLabClient,
    config: Config,
    *,
    source_branch: str,
    title: str,
    description: str = "",
) -> MergeRequest:
    """Create a merge request from ``source_branch`` into the target branch."""
    body: dict[str, Any] = {
        "source_branch": source_branch,
        "target_branch": client.target_branch,
        "title": title,
        "description": description,
        "remove_source_branch": config.gitlab.remove_source_branch,
        "squash": config.gitlab.squash,
    }
    if config.gitlab.labels:
        body["labels"] = ",".join(config.gitlab.labels)
    attempts = 0

    def create_once() -> Any:  # noqa: ANN401 - JSON payload
        nonlocal attempts
        attempts += 1
        if attempts > 1:
            # The previous attempt may have created it before the connection failed.
            existing = find_open_merge_request(client, source_branch)
            if existing is not None:
                return existing
        return _send(client, "POST", "merge_requests", body=body)

    rule = _retry_rule(client, "POST")
    try:
        payload = call_with_retry(
            create_once,
            client.policy,
            operation="GitLab API POST merge_requests",
            should_retry=rule,
            on_retry=client.on_retry,
            sleep=client.sleep,
            clock=client.clock,
            budget=client.budget,
        )
    except RetryExhaustedError as exc:
        msg = f"GitLab API POST merge_requests failed after {exc.attempts} attempts: {exc.last}"
        if exc.budget_exhausted:
            msg = f"{msg}; {BUDGET_USED_UP}"
        raise GitLabError(msg) from exc
    except HttpAttemptError as exc:
        raise GitLabError(_as_error(client, "POST", "merge_requests", exc)) from exc
    if isinstance(payload, MergeRequest):
        return payload
    if not isinstance(payload, Mapping) or "iid" not in payload:
        msg = "GitLab API did not return the created merge request"
        raise GitLabError(msg)
    return _merge_request(payload)


def close_merge_request(client: GitLabClient, iid: int, note: str) -> None:
    """Leave ``note`` on merge request ``iid``, then close it."""
    _request(client, "POST", f"merge_requests/{iid}/notes", body={"body": note})
    _request(client, "PUT", f"merge_requests/{iid}", body={"state_event": "close"})


def ensure_merge_request(
    client: GitLabClient,
    config: Config,
    *,
    source_branch: str,
    title: str,
    description: str = "",
) -> tuple[MergeRequest, bool]:
    """Return the open merge request for the branch, creating it when missing.

    The second element is ``True`` when the merge request was created by this call.
    """
    existing = find_open_merge_request(client, source_branch)
    if existing is not None:
        return existing, False
    return (
        create_merge_request(
            client, config, source_branch=source_branch, title=title, description=description
        ),
        True,
    )


# --- the CI gate: a client from CI variables, notes, labels and open proposals ---------------

JOB_TOKEN_ENV = "CI_JOB_TOKEN"  # noqa: S105 - the variable name, not a token
PER_PAGE = 100
MAX_PAGES = 20  # 2,000 items: far more open merge requests or notes than one gate needs


class MrInfo(NamedTuple):
    """An open merge request as the CI gate's overlap check needs it."""

    iid: int
    source_branch: str
    author: str  # username, "" when GitLab did not say
    web_url: str
    source_project_id: int | None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    labels: tuple[str, ...] = ()


class Note(NamedTuple):
    id: int
    body: str
    created_at: datetime | None = None
    system: bool = False  # GitLab's own notes ("added 1 commit"), not a person's


def client_from_ci_env(
    env: Mapping[str, str],
    *,
    token_env: str = JOB_TOKEN_ENV,
    config: Config | None = None,
    budget: RetryBudget | None = None,
) -> GitLabClient:
    """A client for the project a GitLab CI job runs in: ``CI_API_V4_URL``, ``CI_PROJECT_ID``.

    The token comes from ``token_env``; ``CI_JOB_TOKEN`` is sent in the ``JOB-TOKEN``
    header GitLab expects for job tokens, any other token as ``PRIVATE-TOKEN``. Timeouts
    and retries follow ``config.gitlab`` when a configuration is given.
    """
    token = env.get(token_env, "").strip()
    if not token:
        msg = f"no GitLab token: {token_env} is not set"
        raise GitLabError(msg)
    api_url = env.get("CI_API_V4_URL", "").strip().rstrip("/")
    project = env.get("CI_PROJECT_ID", "").strip()
    if not api_url or not project:
        msg = "CI_API_V4_URL and CI_PROJECT_ID must be set (run inside a GitLab CI job)"
        raise GitLabError(msg)
    target = (
        env.get("CI_MERGE_REQUEST_TARGET_BRANCH_NAME", "").strip()
        or env.get("CI_DEFAULT_BRANCH", "").strip()
    )
    header = "JOB-TOKEN" if token_env == JOB_TOKEN_ENV else "PRIVATE-TOKEN"
    if config is None:
        return GitLabClient(
            api_url,
            project,
            token,
            target,
            30,
            token_env=token_env,
            budget=budget if budget is not None else RetryBudget(),
            token_header=header,
        )
    settings = config.gitlab
    return GitLabClient(
        api_url,
        project,
        token,
        target,
        settings.timeout_seconds,
        token_env=token_env,
        policy=RetryPolicy(
            attempts=settings.retries + 1,
            base_delay=settings.retry_backoff_seconds,
            max_delay=settings.retry_max_backoff_seconds,
        ),
        retry_statuses=frozenset(settings.retry_statuses),
        retry_not_found=settings.retry_not_found,
        budget=budget if budget is not None else RetryBudget(),
        token_header=header,
    )


def _paged(client: GitLabClient, path: str, query: Mapping[str, str]) -> list[Mapping[str, Any]]:
    """Every item of a paginated GET, ``PER_PAGE`` at a time, at most ``MAX_PAGES`` pages."""
    items: list[Mapping[str, Any]] = []
    for page in range(1, MAX_PAGES + 1):
        payload = _request(
            client, "GET", path, query={**query, "per_page": str(PER_PAGE), "page": str(page)}
        )
        if not isinstance(payload, list) or not payload:
            return items
        items.extend(item for item in payload if isinstance(item, Mapping))
        if len(payload) < PER_PAGE:
            return items
    log.warning("GitLab API GET %s: stopped after %d pages", path, MAX_PAGES)
    return items


def _optional_int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def open_merge_requests_detailed(client: GitLabClient, target_branch: str) -> list[MrInfo]:
    """Every open merge request into ``target_branch``, with its author and source project."""
    found: list[MrInfo] = []
    query = {"state": "opened", "target_branch": target_branch}
    for item in _paged(client, "merge_requests", query):
        iid = _optional_int(item.get("iid"))
        if iid is None:
            continue
        author = item.get("author")
        username = author.get("username", "") if isinstance(author, Mapping) else ""
        found.append(
            MrInfo(
                iid,
                str(item.get("source_branch", "")),
                str(username or ""),
                str(item.get("web_url", "")),
                _optional_int(item.get("source_project_id")),
                _timestamp(item.get("created_at")),
                _timestamp(item.get("updated_at")),
                _labels(item.get("labels")),
            )
        )
    return found


def _labels(value: object) -> tuple[str, ...]:
    """Label names of a merge request; GitLab sends names, or objects with ``name``."""
    if not isinstance(value, list):
        return ()
    names = (item.get("name") if isinstance(item, Mapping) else item for item in value)
    return tuple(str(name) for name in names if isinstance(name, str) and name)


def list_notes(client: GitLabClient, iid: int) -> list[Note]:
    """The notes (comments) of merge request ``iid``, oldest first."""
    query = {"sort": "asc", "order_by": "created_at"}
    notes: list[Note] = []
    for item in _paged(client, f"merge_requests/{iid}/notes", query):
        note_id = _optional_int(item.get("id"))
        if note_id is not None:
            notes.append(
                Note(
                    note_id,
                    str(item.get("body") or ""),
                    _timestamp(item.get("created_at")),
                    item.get("system") is True,
                )
            )
    return notes


def has_marker(body: str, marker: str) -> bool:
    """Whether ``body`` carries the hidden comment ``<!-- marker -->`` (spacing ignored)."""
    pattern = r"<!--\s*" + re.escape(marker.strip()) + r"\s*-->"
    return re.search(pattern, body) is not None


def _marked_note(client: GitLabClient, iid: int, marker: str) -> Note | None:
    return next((n for n in list_notes(client, iid) if has_marker(n.body, marker)), None)


def upsert_note(client: GitLabClient, iid: int, body: str, marker: str) -> int:
    """Create or update the one note of merge request ``iid`` that carries ``marker``.

    The note whose body holds ``<!-- marker -->`` is edited in place; without one a note
    is created. A retried create looks for the note first, so a lost response never
    leaves two. Returns the note id.
    """
    path = f"merge_requests/{iid}/notes"
    existing = _marked_note(client, iid, marker)
    if existing is not None:
        _request(client, "PUT", f"{path}/{existing.id}", body={"body": body})
        return existing.id
    attempts = 0

    def create_once() -> Any:  # noqa: ANN401 - JSON payload
        nonlocal attempts
        attempts += 1
        if attempts > 1:
            # The previous attempt may have created it before the connection failed.
            again = _marked_note(client, iid, marker)
            if again is not None:
                _send(client, "PUT", f"{path}/{again.id}", body={"body": body})
                return {"id": again.id}
        return _send(client, "POST", path, body={"body": body})

    try:
        payload = call_with_retry(
            create_once,
            client.policy,
            operation=f"GitLab API POST {path}",
            should_retry=_retry_rule(client, "POST"),
            on_retry=client.on_retry,
            sleep=client.sleep,
            clock=client.clock,
            budget=client.budget,
        )
    except RetryExhaustedError as exc:
        msg = f"GitLab API POST {path} failed after {exc.attempts} attempts: {exc.last}"
        if exc.budget_exhausted:
            msg = f"{msg}; {BUDGET_USED_UP}"
        raise GitLabError(msg) from exc
    except HttpAttemptError as exc:
        raise GitLabError(_as_error(client, "POST", path, exc)) from exc
    note_id = _optional_int(payload.get("id")) if isinstance(payload, Mapping) else None
    if note_id is None:
        msg = "GitLab API did not return the created note"
        raise GitLabError(msg)
    return note_id


def add_note(client: GitLabClient, iid: int, body: str) -> int | None:
    """Add a note to merge request ``iid``; returns its id when GitLab says."""
    payload = _request(client, "POST", f"merge_requests/{iid}/notes", body={"body": body})
    return _optional_int(payload.get("id")) if isinstance(payload, Mapping) else None


def set_labels(
    client: GitLabClient, iid: int, add: Sequence[str] = (), remove: Sequence[str] = ()
) -> None:
    """Add and remove labels on merge request ``iid`` (other labels are left alone)."""
    body: dict[str, str] = {}
    if add:
        body["add_labels"] = ",".join(add)
    if remove:
        body["remove_labels"] = ",".join(remove)
    if body:
        _request(client, "PUT", f"merge_requests/{iid}", body=body)


# --- merge request state for `steersync status` ----------------------------------------------

MR_STATES: tuple[str, ...] = ("opened", "merged", "closed")
# Merged and closed merge requests older than this are not news any more.
RECENT_DAYS = 14


class MergeRequestState(NamedTuple):
    """A merge request of a proposal branch and when it last changed state."""

    iid: int
    url: str
    source_branch: str
    state: str  # opened, merged, closed (locked is reported as opened)
    changed_at: datetime | None  # merged_at, closed_at or updated_at

    def to_dict(self) -> dict[str, object]:
        return {
            "iid": self.iid,
            "url": self.url,
            "source_branch": self.source_branch,
            "state": self.state,
            "changed_at": self.changed_at.isoformat() if self.changed_at else None,
        }


def _timestamp(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _mr_state(item: Mapping[str, Any]) -> MergeRequestState:
    state = str(item.get("state", ""))
    state = "opened" if state == "locked" else state
    stamp = {"merged": "merged_at", "closed": "closed_at"}.get(state, "updated_at")
    return MergeRequestState(
        int(item["iid"]),
        str(item.get("web_url", "")),
        str(item.get("source_branch", "")),
        state,
        _timestamp(item.get(stamp)) or _timestamp(item.get("updated_at")),
    )


def recent_merge_requests(
    client: GitLabClient,
    source_branches: Sequence[str] = (),
    *,
    source_prefix: str | None = None,
    states: Sequence[str] = MR_STATES,
    now: datetime | None = None,
) -> list[MergeRequestState]:
    """The merge requests of proposal branches, newest change first.

    Open ones always; merged and closed ones of the last :data:`RECENT_DAYS` days. Matches
    a branch in ``source_branches`` or one starting with ``source_prefix`` (the user's own
    proposals, whose branches GitLab deletes on merge). One request with a
    single attempt and the client's timeout: callers show this as extra information, so
    every failure is logged at debug level and gives an empty list.
    """
    current = now or datetime.now(UTC)
    since = datetime.fromtimestamp(current.timestamp() - RECENT_DAYS * 86_400, UTC)
    query = {
        "state": "all",
        "target_branch": client.target_branch,
        "order_by": "updated_at",
        "sort": "desc",
        "per_page": "100",
    }
    try:
        payload = _send(client, "GET", "merge_requests", query=query)
        items = [item for item in payload if isinstance(item, Mapping)] if payload else []
        found = [_mr_state(item) for item in items]
    except (HttpAttemptError, GitLabError, OSError, KeyError, TypeError, ValueError) as exc:
        log.debug("could not read merge request states: %s", exc)
        return []
    wanted = set(source_branches)

    def relevant(mr: MergeRequestState) -> bool:
        if mr.state not in states:
            return False
        if mr.state != "opened" and (mr.changed_at is None or mr.changed_at < since):
            return False
        mine = bool(source_prefix) and mr.source_branch.startswith(source_prefix or "")
        return mr.source_branch in wanted or mine

    return [mr for mr in found if relevant(mr)]


# --- the CI gate: one issue for a red default branch (R13) -----------------------------------


def _open_issue_with_label(client: GitLabClient, label: str) -> int | None:
    """The iid of the oldest open issue carrying ``label``, or None."""
    payload = _request(
        client,
        "GET",
        "issues",
        query={
            "state": "opened",
            "labels": label,
            "order_by": "created_at",
            "sort": "asc",
            "per_page": "1",
        },
    )
    items = payload if isinstance(payload, list) else []
    for item in items:
        if isinstance(item, Mapping) and (iid := _optional_int(item.get("iid"))) is not None:
            return iid
    return None


def create_or_update_issue(client: GitLabClient, *, title: str, body: str, label: str) -> int:
    """Open one issue labelled ``label``, or add ``body`` as a note to the open one.

    Returns the issue iid. A retried create looks for the issue first, so a lost response
    never opens two.
    """
    existing = _open_issue_with_label(client, label)
    if existing is not None:
        _request(client, "POST", f"issues/{existing}/notes", body={"body": body})
        return existing
    attempts = 0

    def create_once() -> Any:  # noqa: ANN401 - JSON payload
        nonlocal attempts
        attempts += 1
        if attempts > 1:
            # The previous attempt may have created it before the connection failed.
            again = _open_issue_with_label(client, label)
            if again is not None:
                return {"iid": again}
        return _send(
            client,
            "POST",
            "issues",
            body={"title": title, "description": body, "labels": label},
        )

    try:
        payload = call_with_retry(
            create_once,
            client.policy,
            operation="GitLab API POST issues",
            should_retry=_retry_rule(client, "POST"),
            on_retry=client.on_retry,
            sleep=client.sleep,
            clock=client.clock,
            budget=client.budget,
        )
    except RetryExhaustedError as exc:
        msg = f"GitLab API POST issues failed after {exc.attempts} attempts: {exc.last}"
        if exc.budget_exhausted:
            msg = f"{msg}; {BUDGET_USED_UP}"
        raise GitLabError(msg) from exc
    except HttpAttemptError as exc:
        raise GitLabError(_as_error(client, "POST", "issues", exc)) from exc
    iid = _optional_int(payload.get("iid")) if isinstance(payload, Mapping) else None
    if iid is None:
        msg = "GitLab API did not return the created issue"
        raise GitLabError(msg)
    return iid
