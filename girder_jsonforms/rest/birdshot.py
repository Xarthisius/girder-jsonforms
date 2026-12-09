"""``/birdshot``: the AIMDL-style data API for the curated BIRDSHOT tree.

Same routes as ``/aimdl`` (count, datatype, datafiles, partition,
partition/details). The differences:

* the base parent defaults to the curated BIRDSHOT collection
  (``BIRDSHOT_COLLECTION_ID``), and ``datatype`` is scoped to it;
* items are listed whether or not they carry an IGSN: iteration-wide files in
  ``_shared/`` and the VAM-B files have none;
* filters may name the BIRDSHOT metadata (iteration, optimizer, fabrication,
  batch, sample, method);
* a partition is one sample: the key is the IGSN alone. BIRDSHOT files have no
  reliable experiment date, and one sample's files of one data type are small
  enough to process together.
"""

import hashlib
import os

import dateutil.parser

from girder.api import access
from girder.api.describe import Description, autoDescribeRoute
from girder.api.rest import filtermodel
from girder.constants import AccessType
from girder.exceptions import RestException
from girder.models.collection import Collection
from girder.models.item import Item

from .aimdl import ALLOWED_FIELDS, BaseLabResource

_BIRDSHOT_COLLECTION_ID = os.environ.get("BIRDSHOT_COLLECTION_ID")

BIRDSHOT_FIELDS = ALLOWED_FIELDS | {
    "meta.iteration",
    "meta.optimizer",
    "meta.fabrication",
    "meta.batch",
    "meta.sample",
    "meta.method",
}


class BIRDSHOT(BaseLabResource):
    allowed_fields = BIRDSHOT_FIELDS
    require_igsn = False

    def __init__(self):
        self.resourceName = "birdshot"
        super().__init__()

    @staticmethod
    def _get_base_parent(parentType=None, parentId=None, user=None):
        if not parentType or not parentId:
            if not _BIRDSHOT_COLLECTION_ID:
                raise RestException(
                    "BIRDSHOT_COLLECTION_ID is not set; pass baseParentType and "
                    "baseParentId.",
                    code=400,
                )
            parentType, parentId = "collection", _BIRDSHOT_COLLECTION_ID
        if parentType != "collection":
            raise RestException("Invalid parent type: {}".format(parentType), code=400)
        parent = Collection().load(parentId, user=user, level=AccessType.READ, exc=True)
        return {"baseParentId": parent["_id"], "baseParentType": "collection"}

    @access.user
    @autoDescribeRoute(
        Description("List the BIRDSHOT data types.")
        .param("baseParentId", "The curated collection.", required=False)
        .param("baseParentType", "The type of the parent", enum=["collection"], required=False)
    )
    def get_datatypes(self, baseParentId=None, baseParentType=None):
        q = self._get_base_parent(baseParentType, baseParentId, self.getCurrentUser())
        return sorted(t for t in Item().collection.distinct("meta.data_type", q) if t)

    @access.user
    @autoDescribeRoute(
        Description(
            "Partitions with data of a given type: one per sample, keyed by IGSN. "
            "The value is a fingerprint of the partition's files, which changes "
            "when one is added, removed or replaced."
        )
        .param("dataType", "The data type to filter items by.", required=True)
        .param("since", "Only partitions with items updated since this date (ISO 8601).", required=False)
        .param("baseParentId", "The curated collection.", required=False)
        .param("baseParentType", "The type of the parent", enum=["collection"], required=False)
    )
    def list_partitions(self, dataType, since, baseParentType, baseParentId):
        user = self.getCurrentUser()
        q = {"meta.data_type": dataType, "meta.igsn": {"$exists": True}}
        q.update(self._get_base_parent(baseParentType, baseParentId, user))
        if since:
            q["updated"] = {"$gt": dateutil.parser.parse(since)}
        fields = {"meta.igsn": 1, "meta.checksum": 1, "size": 1, "updated": 1, "folderId": 1}
        parts = {}
        for item in self._find_readable_items(q, user=user, fields=fields):
            sha = (item.get("meta", {}).get("checksum") or {}).get("sha256")
            # without a content checksum, fall back to what identifies the file version
            parts.setdefault(item["meta"]["igsn"], []).append(
                sha or "{}:{}:{}".format(item["_id"], item.get("size"), item.get("updated"))
            )
        return {
            igsn: hashlib.sha256("".join(sorted(v)).encode()).hexdigest()
            for igsn, v in sorted(parts.items())
        }

    @access.user
    @autoDescribeRoute(
        Description("All items of one partition (one sample's IGSN) for a data type.")
        .param("key", "The partition key: an IGSN.", required=True)
        .param("dataType", "The data type to filter items by.", required=False)
        .param("baseParentId", "The curated collection.", required=False)
        .param("baseParentType", "The type of the parent", enum=["collection"], required=False)
    )
    @filtermodel(model=Item)
    def get_partition(self, key, dataType, baseParentType, baseParentId):
        user = self.getCurrentUser()
        q = {"meta.igsn": key}
        if dataType:
            q["meta.data_type"] = dataType
        q.update(self._get_base_parent(baseParentType, baseParentId, user))
        return Item().findWithPermissions(q, user=user, level=AccessType.READ)
