"""Synthetic Jira transport and isolated database contract; never live Jira."""
from dataclasses import dataclass
import json
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

import main
from app.core.auth import AuthenticatedUser, current_user
from app.core.auth_config import AuthSettings
from app.core.config import get_settings
from app.core.db import get_db
from app.core.deps import ProjectContext, project_manage
from app.core.errors import ServiceError
from app.models import AcceptanceCriterion, Requirement
from app.services import jira

CSV = b'''Issue key,Issue id,Issue Type,Summary,Description,Custom field (Acceptance Criteria),Parent key
SHOP-1,100,Epic,Checkout,Customers check out,,
SHOP-2,101,Story,Pay by card,Story context,"- Valid card submits
- Receipt appears",SHOP-1
OTHER-3,102,Story,Other project,Ignore,Not selected,
SHOP-4,103,Bug,Ignore,Ignore,Not selected,
'''


def test_csv_import_only_epics_stories_and_explicit_criteria():
    rows, limited = jira.parse_csv(CSV, "SHOP")
    assert not limited
    assert [row.key for row in rows] == ["SHOP-1", "SHOP-2"]
    assert rows[0].criteria == ()
    assert rows[1].criteria == ("Valid card submits", "Receipt appears")
    assert rows[1].parent_key == "SHOP-1"
    assert rows[1].issue_id == "101"


def test_adf_heading_preserves_only_explicit_criteria():
    doc = {"type": "doc", "content": [
        {"type": "paragraph", "content": [{"type": "text", "text": "General description"}]},
        {"type": "heading", "content": [{"type": "text", "text": "Acceptance Criteria"}]},
        {"type": "bulletList", "content": [
            {"type": "listItem", "content": [{"type": "paragraph", "content": [{"type": "text", "text": "Receipt appears"}]}]},
            {"type": "listItem", "content": [{"type": "paragraph", "content": [{"type": "text", "text": "Confirmation is sent"}]}]},
        ]},
        {"type": "heading", "content": [{"type": "text", "text": "Implementation notes"}]},
        {"type": "paragraph", "content": [{"type": "text", "text": "Not a criterion"}]},
    ]}
    description = jira.text_from_adf(doc)
    assert jira.explicit_criteria(description, "") == ("Receipt appears", "Confirmation is sent")
    assert jira.explicit_criteria("A missing criterion", "") == ()
    assert jira.explicit_criteria("", "Given a valid card\nWhen I submit\nThen receipt appears") == (
        "Given a valid card\nWhen I submit\nThen receipt appears",)


@pytest.mark.parametrize("site", ["http://example.atlassian.net", "https://evil.com", "a.atlassian.net.evil.com",
    "https://foo.atlassian.net@evil.com", "https://foo.atlassian.net:444", "https://foo.atlassian.net/path"])
def test_site_rejects_untrusted_origins(site):
    with pytest.raises(ServiceError):
        jira.normalize_site(site)


def test_invalid_csv_and_jql_input():
    with pytest.raises(ServiceError):
        jira.parse_csv(b"wrong,header\na,b", "SHOP")
    with pytest.raises(ServiceError):
        jira.validate_project_key('SHOP" OR project = "SECRET')
    assert jira.normalize_site("EXAMPLE.atlassian.net/") == "https://example.atlassian.net"


@dataclass
class ScalarRows:
    values: list
    def all(self):
        return self.values


class FakeDB:
    """The storage contract test checks ORM values; Postgres e2e below checks actual persistence."""
    def __init__(self):
        self.rows = []
        self.commits = 0
    def scalar(self, statement):
        return None
    def scalars(self, statement):
        return ScalarRows([row.source for row in self.rows if isinstance(row, Requirement)])
    def add(self, item):
        self.rows.append(item)
    def flush(self):
        pass
    def commit(self):
        self.commits += 1
    def rollback(self):
        pass


@pytest.fixture
def configured(monkeypatch):
    auth = AuthSettings(
        development=True, frontend_origins=("http://localhost:3000",), backend_origin="http://localhost:8000",
        flow_encryption_key=Fernet.generate_key().decode(),
    )
    previous_auth = getattr(main.app.state, "auth_settings", AuthSettings(development=True))
    main.app.state.auth_settings = auth
    monkeypatch.setenv("JIRA_OAUTH_CLIENT_ID", "synthetic-id")
    monkeypatch.setenv("JIRA_OAUTH_CLIENT_SECRET", "synthetic-secret")
    get_settings.cache_clear()
    user = AuthenticatedUser(str(uuid4()), "demo@example.com")
    context = ProjectContext(str(uuid4()), user, "owner")
    db = FakeDB()
    original = dict(main.app.dependency_overrides)
    main.app.dependency_overrides.update({current_user: lambda: user, project_manage: lambda: context, get_db: lambda: db})
    monkeypatch.setattr(jira, "_resolve", lambda db, pid, user: context)
    yield SimpleNamespace(context=context, db=db, client=TestClient(main.app, base_url="http://localhost:8000", follow_redirects=False))
    main.app.dependency_overrides.clear()
    main.app.dependency_overrides.update(original)
    main.app.state.auth_settings = previous_auth
    get_settings.cache_clear()


def test_csv_route_idempotent_missing_criteria_not_approved(configured):
    c = configured
    path = f"/projects/{c.context.project_id}/imports/jira/csv"
    def upload():
        return c.client.post(path, data={"site": "demo.atlassian.net", "project_key": "SHOP"},
                             files={"file": ("jira.csv", CSV, "text/csv")})
    response = upload()
    assert response.status_code == 201, response.text
    assert response.json() == {"created": 2, "skipped": 0, "needs_clarification": 1, "limited": False}
    rows = [item for item in c.db.rows if isinstance(item, Requirement)]
    assert [row.approval_status for row in rows] == ["needs_clarification", "draft"]
    assert rows[1].source["jira_parent_key"] == "SHOP-1"
    assert [item.text for item in c.db.rows if isinstance(item, AcceptanceCriterion)] == ["Valid card submits", "Receipt appears"]
    rows[1].approval_status = "approved"
    replay = upload()
    assert replay.json()["skipped"] == 2
    assert len([row for row in c.db.rows if isinstance(row, Requirement)]) == 2
    assert rows[1].approval_status == "approved"


def test_oauth_callback_fixed_hosts_and_project_scope(configured, monkeypatch):
    c = configured
    cloud_id = str(uuid4())
    calls = []
    def remote(request):
        calls.append(str(request.url))
        if request.url.path == "/oauth/token":
            assert request.url.host == "auth.atlassian.com"
            assert json.loads(request.content)["code"] == "fixture-code"
            return httpx.Response(200, json={"access_token": "fixture-token"})
        assert request.url.host == "api.atlassian.com"
        assert request.headers["Authorization"] == "Bearer fixture-token"
        if request.url.path == "/oauth/token/accessible-resources":
            return httpx.Response(200, json=[{"id": cloud_id, "url": "https://demo.atlassian.net", "scopes": [jira.SCOPE]}])
        assert request.url.path == f"/ex/jira/{cloud_id}/rest/api/3/search/jql"
        query = json.loads(request.content)
        assert query["jql"] == 'project = "SHOP" AND issuetype in (Epic, Story) ORDER BY key ASC'
        assert "customfield_10042" in query["fields"]
        if "nextPageToken" not in query:
            return httpx.Response(200, json={"issues": [{"id": "100", "key": "SHOP-1", "fields": {
                "summary": "Checkout", "issuetype": {"name": "Epic"}, "description": ""}}], "nextPageToken": "next"})
        assert query["nextPageToken"] == "next"
        return httpx.Response(200, json={"isLast": True, "issues": [{"id": "101", "key": "SHOP-2", "fields": {
            "summary": "Pay", "issuetype": {"name": "Story"}, "description": "Story context",
            "customfield_10042": "- Show receipt", "parent": {"key": "SHOP-1"}}}]})
    monkeypatch.setattr(main.app.state, "jira_transport", httpx.MockTransport(remote), raising=False)
    response = c.client.post(f"/projects/{c.context.project_id}/imports/jira/authorize",
        headers={"Origin": "http://localhost:3000"}, json={"site": "demo.atlassian.net", "project_key": "SHOP", "acceptance_field": "customfield_10042"})
    assert response.status_code == 200, response.text
    assert "HttpOnly" in response.headers["set-cookie"]
    auth_url = urlsplit(response.json()["authorization_url"])
    assert auth_url.hostname == "auth.atlassian.com"
    state = parse_qs(auth_url.query)["state"][0]
    blocked = c.client.get(jira.CALLBACK + "?state=" + "a" * 43 + "&code=fixture-code")
    assert blocked.status_code == 400 and not calls
    callback = c.client.get(jira.CALLBACK + "?state=" + state + "&code=fixture-code")
    assert callback.status_code == 303
    assert parse_qs(urlsplit(callback.headers["Location"]).query)["created"] == ["2"]
    assert "fixture-token" not in str(callback.headers) and len(calls) == 4
    assert c.client.get(jira.CALLBACK + "?state=" + state + "&code=fixture-code").status_code == 400
    assert len(calls) == 4


def test_anonymous_cannot_import():
    original = dict(main.app.dependency_overrides)
    try:
        main.app.dependency_overrides.clear()
        c = TestClient(main.app)
        path = f"/projects/{uuid4()}/imports/jira"
        assert c.post(path + "/authorize", json={"site": "demo.atlassian.net", "project_key": "SHOP"}).status_code == 401
        assert c.get(jira.CALLBACK).status_code == 401
    finally:
        main.app.dependency_overrides.update(original)
