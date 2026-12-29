"""Real database test; run against a disposable migrated test database."""
from test_integration import setup
from test_jira_import import CSV


def test_jira_issue_import_review_and_run_snapshot(setup):
    s = setup
    path = f"/projects/{s.context.project_id}"
    response = s.client.post(path + "/imports/jira/csv", data={"site": "demo.atlassian.net", "project_key": "SHOP"},
                             files={"file": ("jira.csv", CSV, "text/csv")})
    assert response.status_code == 201, response.text
    assert response.json()["created"] == 2
    rows = s.client.get(path + "/requirements").json()["items"]
    story = next(row for row in rows if row["source"].get("jira_issue_key") == "SHOP-2")
    epic = next(row for row in rows if row["source"].get("jira_issue_key") == "SHOP-1")
    assert story["approval_status"] == "draft" and epic["approval_status"] == "needs_clarification"
    run_path = path + f"/environments/{s.eid}/runs"
    assert s.client.post(run_path, json={"requirement_ids": [story["id"]]}).status_code == 409
    assert s.client.post(path + f"/requirements/{epic['id']}/approval", json={"approved": True}).status_code == 409
    assert s.client.post(path + f"/requirements/{story['id']}/approval", json={"approved": True}).status_code == 200
    run = s.client.post(run_path, json={"requirement_ids": [story["id"]]})
    assert run.status_code == 202
    assert run.json()["requirement_snapshots"][0]["criteria"][0]["text"] == "Valid card submits"
    duplicate = s.client.post(path + "/imports/jira/csv", data={"site": "demo.atlassian.net", "project_key": "SHOP"},
                             files={"file": ("jira.csv", CSV, "text/csv")})
    assert duplicate.json()["skipped"] == 2
    assert s.client.get(path + f"/requirements/{story['id']}").json()["approval_status"] == "approved"
