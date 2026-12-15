"""Resolving an IGSN to its record, and to the sample behind it.

Server-level tests only, per the split this repo keeps between ``server``-backed
and model-level modules (pytest-girder's plugin loading is process-global).
"""

import json

import pytest
from bson import ObjectId
from girder.constants import AccessType, TokenScope
from girder.models.folder import Folder
from girder.models.item import Item
from girder.models.token import Token
from pytest_girder.assertions import assertStatus, assertStatusOk

from ..models.deposition import Deposition as DepositionModel

METADATA = {
    "titles": [{"title": "Scanned Sample"}],
    "creators": [{"name": "Test Creator", "nameType": "Organizational"}],
    "publisher": {"name": "Test Publisher"},
    "publicationYear": "2026",
    "descriptions": [
        {"description": "Test description", "descriptionType": "Abstract"}
    ],
}


def lookup(server, user, **params):
    return server.request(
        path="/deposition", method="GET", user=user, params=params
    )


@pytest.fixture
def batch(server, admin, igsn_settings, eagerWorkerTasks):
    """A tracked deposition with three batch children under it.

    ``track`` gives the parent a sample, which is what a scanner is really
    after; the children are what a prefix match wrongly picks up.
    """
    resp = server.request(
        path="/deposition",
        method="POST",
        user=admin,
        params={
            "prefix": "ABCDEF",
            "batch": 3,
            "track": True,
            "metadata": json.dumps(METADATA),
        },
    )
    assertStatusOk(resp)
    parent = resp.json
    assert parent["sampleId"] is not None

    children = lookup(server, admin, igsnPrefix=parent["igsn"], limit=0)
    assertStatusOk(children)
    assert len(children.json) == 4
    return parent


@pytest.mark.plugin("sample_tracker")
@pytest.mark.plugin("wholetale")
@pytest.mark.plugin("jsonforms")
class TestExactIgsnLookup:
    def test_an_exact_igsn_excludes_the_batch_children(self, server, admin, batch):
        resp = lookup(server, admin, igsn=batch["igsn"])

        assertStatusOk(resp)
        assert [d["igsn"] for d in resp.json] == [batch["igsn"]]

    def test_a_child_resolves_to_itself(self, server, admin, batch):
        child = f"{batch['igsn']}-002"

        resp = lookup(server, admin, igsn=child)

        assertStatusOk(resp)
        assert [d["igsn"] for d in resp.json] == [child]

    def test_a_prefix_still_matches_the_whole_family(self, server, admin, batch):
        """Regression guard: other callers depend on prefix semantics."""
        resp = lookup(server, admin, igsnPrefix=batch["igsn"], limit=0)

        assertStatusOk(resp)
        igsns = sorted(d["igsn"] for d in resp.json)
        assert igsns == [
            batch["igsn"],
            f"{batch['igsn']}-001",
            f"{batch['igsn']}-002",
            f"{batch['igsn']}-003",
        ]

    def test_lower_case_input_resolves(self, server, admin, batch):
        """A label is read as printed; IGSNs are stored upper-case."""
        resp = lookup(server, admin, igsn=batch["igsn"].lower())

        assertStatusOk(resp)
        assert [d["igsn"] for d in resp.json] == [batch["igsn"]]

    def test_surrounding_whitespace_is_ignored(self, server, admin, batch):
        resp = lookup(server, admin, igsn=f"  {batch['igsn']}\n")

        assertStatusOk(resp)
        assert [d["igsn"] for d in resp.json] == [batch["igsn"]]

    def test_an_unknown_igsn_is_an_empty_list(self, server, admin, batch):
        resp = lookup(server, admin, igsn="ABCDEF99999")

        assertStatusOk(resp)
        assert resp.json == []

    def test_igsn_and_igsn_prefix_together_are_rejected(self, server, admin, batch):
        resp = lookup(server, admin, igsn=batch["igsn"], igsnPrefix="ABCDEF")

        assertStatus(resp, 400)
        assert "not both" in resp.json["message"]


@pytest.mark.plugin("sample_tracker")
@pytest.mark.plugin("wholetale")
@pytest.mark.plugin("jsonforms")
class TestSampleIdInTheListResponse:
    """The point of the lookup: the trackable sample behind the identifier."""

    def test_a_reader_of_the_sample_sees_its_id(self, server, admin, batch):
        resp = lookup(server, admin, igsn=batch["igsn"])

        assertStatusOk(resp)
        assert resp.json[0]["sampleId"] == batch["sampleId"]

    def test_a_prefix_match_carries_it_too(self, server, admin, batch):
        resp = lookup(server, admin, igsnPrefix=batch["igsn"], limit=0)

        assertStatusOk(resp)
        parent = next(d for d in resp.json if d["igsn"] == batch["igsn"])
        assert parent["sampleId"] == batch["sampleId"]

    def test_someone_who_cannot_read_the_sample_gets_none(
        self, server, admin, user, batch
    ):
        """Deposition.filter() nulls it, which is what makes exposing it safe.

        The deposition is readable, the sample it points at is not.
        """
        deposition = DepositionModel().load(batch["_id"], force=True)
        DepositionModel().setUserAccess(
            deposition, user, AccessType.READ, save=True
        )

        resp = lookup(server, user, igsn=batch["igsn"])

        assertStatusOk(resp)
        assert [d["igsn"] for d in resp.json] == [batch["igsn"]]
        assert resp.json[0]["sampleId"] is None

    def test_the_sample_lookup_route_still_works(self, server, admin, batch):
        """The reverse direction, sample -> depositions, is untouched."""
        resp = lookup(server, admin, sampleId=batch["sampleId"])

        assertStatusOk(resp)
        assert [d["igsn"] for d in resp.json] == [batch["igsn"]]


@pytest.mark.plugin("sample_tracker")
@pytest.mark.plugin("wholetale")
@pytest.mark.plugin("jsonforms")
class TestBatchTreeListing:
    """Paging through parents and expanding children one level at a time."""

    def test_top_level_leaves_out_the_children(self, server, admin, batch):
        resp = lookup(server, admin, topLevel=True, limit=0)

        assertStatusOk(resp)
        assert [d["igsn"] for d in resp.json] == [batch["igsn"]]

    def test_parent_id_lists_its_direct_children(self, server, admin, batch):
        resp = lookup(server, admin, parentId=batch["_id"], limit=0)

        assertStatusOk(resp)
        assert [d["igsn"] for d in resp.json] == [
            f"{batch['igsn']}-001",
            f"{batch['igsn']}-002",
            f"{batch['igsn']}-003",
        ]

    def test_grandchildren_stay_under_their_own_parent(self, server, admin, batch):
        child = DepositionModel().findOne({"igsn": f"{batch['igsn']}-002"})
        resp = server.request(
            path=f"/deposition/{child['_id']}/split",
            method="POST",
            user=admin,
            params={"batch": 2},
        )
        assertStatusOk(resp)

        children = lookup(server, admin, parentId=batch["_id"], childCount=True)
        grandchildren = lookup(server, admin, parentId=child["_id"], limit=0)

        assertStatusOk(children)
        assert {d["igsn"]: d["childCount"] for d in children.json} == {
            f"{batch['igsn']}-001": 0,
            f"{batch['igsn']}-002": 2,
            f"{batch['igsn']}-003": 0,
        }
        assertStatusOk(grandchildren)
        assert [d["igsn"] for d in grandchildren.json] == [
            f"{batch['igsn']}-002-001",
            f"{batch['igsn']}-002-002",
        ]

    def test_child_count_is_opt_in(self, server, admin, batch):
        plain = lookup(server, admin, igsn=batch["igsn"])
        counted = lookup(server, admin, igsn=batch["igsn"], childCount=True)

        assertStatusOk(plain)
        assert "childCount" not in plain.json[0]
        assertStatusOk(counted)
        assert counted.json[0]["childCount"] == 3

    def test_child_count_only_counts_readable_children(
        self, server, admin, user, batch
    ):
        deposition = DepositionModel().load(batch["_id"], force=True)
        DepositionModel().setUserAccess(deposition, user, AccessType.READ, save=True)

        resp = lookup(server, user, igsn=batch["igsn"], childCount=True)

        assertStatusOk(resp)
        assert resp.json[0]["childCount"] == 0

    def test_top_level_and_parent_id_together_are_rejected(
        self, server, admin, batch
    ):
        resp = lookup(server, admin, topLevel=True, parentId=batch["_id"])

        assertStatus(resp, 400)
        assert "not both" in resp.json["message"]

    def test_a_malformed_parent_id_is_rejected(self, server, admin, batch):
        resp = lookup(server, admin, parentId="nope")

        assertStatus(resp, 400)
        assert "Invalid parentId" in resp.json["message"]

    def test_child_count_keeps_the_total_count_header(self, server, admin, batch):
        resp = lookup(server, admin, topLevel=True, childCount=True, limit=1)

        assertStatusOk(resp)
        assert int(resp.headers["Girder-Total-Count"]) == 1

    def test_children_of_a_deleted_parent_surface_at_the_top(
        self, server, admin, batch
    ):
        """Deleting a deposition leaves its children behind; they must stay reachable."""
        DepositionModel().collection.delete_one({"_id": ObjectId(batch["_id"])})

        resp = lookup(server, admin, topLevel=True, limit=0)

        assertStatusOk(resp)
        assert [d["igsn"] for d in resp.json] == [
            f"{batch['igsn']}-001",
            f"{batch['igsn']}-002",
            f"{batch['igsn']}-003",
        ]

    def test_a_child_whose_parent_is_below_the_level_surfaces_at_the_top(
        self, server, admin, user, batch
    ):
        """E.g. a user who can only write a parent owns the child they split off it."""
        parent = DepositionModel().load(batch["_id"], force=True)
        DepositionModel().setUserAccess(parent, user, AccessType.WRITE, save=True)
        child = DepositionModel().findOne({"igsn": f"{batch['igsn']}-002"})
        DepositionModel().setUserAccess(child, user, AccessType.ADMIN, save=True)

        owned = lookup(server, user, topLevel=True, level=AccessType.ADMIN, limit=0)
        readable = lookup(server, user, topLevel=True, level=AccessType.READ, limit=0)

        assertStatusOk(owned)
        assert [d["igsn"] for d in owned.json] == [child["igsn"]]
        # Where the parent is visible, the child is reached by expanding it.
        assertStatusOk(readable)
        assert [d["igsn"] for d in readable.json] == [batch["igsn"]]

    def test_top_level_narrows_a_search(self, server, admin, batch):
        resp = lookup(server, admin, q=batch["igsn"], topLevel=True, limit=0)

        assertStatusOk(resp)
        assert [d["igsn"] for d in resp.json] == [batch["igsn"]]

    def test_a_match_whose_parent_does_not_match_surfaces_at_the_top(
        self, server, admin, batch
    ):
        """The parent is not listed, so expanding it cannot be the way in."""
        resp = lookup(server, admin, q="-002", topLevel=True, limit=0)

        assertStatusOk(resp)
        assert [d["igsn"] for d in resp.json] == [f"{batch['igsn']}-002"]

    def test_an_empty_search_is_no_filter(self, server, admin, batch):
        resp = lookup(server, admin, q="", topLevel=True, limit=0)

        assertStatusOk(resp)
        assert [d["igsn"] for d in resp.json] == [batch["igsn"]]

    def test_sample_id_honours_the_tree_options(self, server, admin, batch):
        counted = lookup(server, admin, sampleId=batch["sampleId"], childCount=True)
        children = lookup(
            server, admin, sampleId=batch["sampleId"], parentId=batch["_id"]
        )

        assertStatusOk(counted)
        assert [(d["igsn"], d["childCount"]) for d in counted.json] == [
            (batch["igsn"], 3)
        ]
        assertStatusOk(children)
        assert children.json == []


@pytest.mark.plugin("sample_tracker")
@pytest.mark.plugin("wholetale")
@pytest.mark.plugin("jsonforms")
class TestNarrowScopedTokens:
    """What an MCP client gets with a ``core.data.read`` token, not a session.

    A public endpoint with no ``scope=`` treats such a token as anonymous, so
    without one a private record the user can read silently goes missing.
    """

    @pytest.fixture
    def readable(self, admin, user, batch):
        deposition = DepositionModel().load(batch["_id"], force=True)
        assert not deposition.get("public")
        DepositionModel().setUserAccess(deposition, user, AccessType.READ, save=True)
        return deposition

    @staticmethod
    def token(user, scope):
        return Token().createToken(user, days=1, scope=[scope])

    def test_the_list_sees_a_private_deposition(self, server, user, readable):
        resp = server.request(
            path="/deposition",
            params={"igsn": readable["igsn"]},
            token=self.token(user, TokenScope.DATA_READ),
        )

        assertStatusOk(resp)
        assert [d["igsn"] for d in resp.json] == [readable["igsn"]]

    def test_a_token_without_data_read_is_still_anonymous(
        self, server, user, readable
    ):
        resp = server.request(
            path="/deposition",
            params={"igsn": readable["igsn"]},
            token=self.token(user, TokenScope.USER_INFO_READ),
        )

        assertStatusOk(resp)
        assert resp.json == []

    def test_get_and_assets_accept_it(self, server, user, readable):
        token = self.token(user, TokenScope.DATA_READ)

        record = server.request(path=f"/deposition/{readable['_id']}", token=token)
        assets = server.request(
            path=f"/deposition/{readable['_id']}/assets", token=token
        )

        assertStatusOk(record)
        assert record.json["igsn"] == readable["igsn"]
        assertStatusOk(assets)

    def test_item_query_finds_the_samples_data(self, server, user, readable):
        folder = Folder().createFolder(user, "data", parentType="user", creator=user)
        item = Item().createItem("scan.tif", user, folder)
        # Straight to Mongo: setMetadata's save hook propagates IGSN-tagged
        # items into AIMDL, whose collection this module does not create.
        Item().collection.update_one(
            {"_id": item["_id"]}, {"$set": {"meta.igsn": f"{readable['igsn']}-001"}}
        )

        resp = server.request(
            path="/item/query",
            params={
                "query": json.dumps(
                    {"meta.igsn": {"$regex": f"^{readable['igsn']}"}}
                )
            },
            token=self.token(user, TokenScope.DATA_READ),
        )

        assertStatusOk(resp)
        assert [i["name"] for i in resp.json] == ["scan.tif"]
