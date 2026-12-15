"""Listing and fetching projects: narrow-scoped tokens and the samples filter."""

import json

import pytest
from bson import ObjectId
from girder.constants import TokenScope
from girder.models.token import Token
from pytest_girder.assertions import assertStatusOk

from ..models.project import Project as ProjectModel


def create(server, user, name, samples=()):
    resp = server.request(
        path="/project",
        method="POST",
        body=json.dumps({"name": name}),
        type="application/json",
        user=user,
    )
    assertStatusOk(resp)
    assert not resp.json.get("public")
    if samples:
        # Straight to Mongo: PUT .../samples needs the manage_samples flag and
        # fires the AIMDL sync, neither of which these tests are about.
        ProjectModel().collection.update_one(
            {"_id": ObjectId(resp.json["_id"])},
            {"$set": {"samples": list(samples)}},
        )
    return resp.json


@pytest.fixture
def project(server, user):
    return create(server, user, "Shock response of amorphous alloys")


def token(user, scope):
    return Token().createToken(user, days=1, scope=[scope])


@pytest.mark.plugin("jsonforms")
class TestNarrowScopedTokens:
    """What an MCP client gets with a ``core.data.read`` token, not a session.

    A public endpoint with no ``scope=`` treats a narrow token as anonymous, so
    a private project its user can read would silently go missing.
    """

    def test_the_list_sees_a_private_project(self, server, user, project):
        resp = server.request(
            path="/project", token=token(user, TokenScope.DATA_READ)
        )

        assertStatusOk(resp)
        assert [p["_id"] for p in resp.json] == [project["_id"]]

    def test_a_token_without_data_read_is_still_anonymous(
        self, server, user, project
    ):
        resp = server.request(
            path="/project", token=token(user, TokenScope.USER_INFO_READ)
        )

        assertStatusOk(resp)
        assert resp.json == []

    def test_get_accepts_it(self, server, user, project):
        resp = server.request(
            path=f"/project/{project['_id']}",
            token=token(user, TokenScope.DATA_READ),
        )

        assertStatusOk(resp)
        assert resp.json["name"] == project["name"]


@pytest.mark.plugin("jsonforms")
class TestSamplesFilter:
    @pytest.fixture
    def projects(self, server, user):
        return {
            "parent": create(server, user, "Parent", ["ABCDEF00001"]),
            "child": create(server, user, "Child", ["ABCDEF00001-002"]),
            "other": create(server, user, "Other", ["ABCDEF000012"]),
            "none": create(server, user, "None"),
        }

    @staticmethod
    def names(server, user, samples):
        resp = server.request(path="/project", user=user, params={"samples": samples})
        assertStatusOk(resp)
        return {p["name"] for p in resp.json}

    def test_an_exact_igsn(self, server, user, projects):
        assert self.names(server, user, "ABCDEF00001") == {"Parent"}

    def test_a_batch_child_is_held_through_its_ancestors(
        self, server, user, projects
    ):
        assert self.names(server, user, "ABCDEF00001-002-003") == {
            "Parent",
            "Child",
        }

    def test_a_sibling_is_not_held_by_the_child_project(
        self, server, user, projects
    ):
        assert self.names(server, user, "ABCDEF00001-001") == {"Parent"}

    def test_a_longer_igsn_sharing_the_prefix_does_not_match(
        self, server, user, projects
    ):
        assert self.names(server, user, "ABCDEF000012") == {"Other"}

    def test_a_list_matches_any_and_is_case_insensitive(
        self, server, user, projects
    ):
        assert self.names(server, user, " abcdef000012 , ABCDEF00001-002") == {
            "Parent",
            "Child",
            "Other",
        }

    def test_only_readable_projects_are_listed(self, server, user, admin, projects):
        create(server, admin, "Admin's own", ["ABCDEF00001"])

        assert self.names(server, user, "ABCDEF00001") == {"Parent"}

    def test_without_it_every_project_is_listed(self, server, user, projects):
        resp = server.request(path="/project", user=user)

        assertStatusOk(resp)
        assert len(resp.json) == 4
