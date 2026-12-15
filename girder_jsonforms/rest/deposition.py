import datetime
import logging
import re
import urllib.parse

import pymongo
import requests
from bson import ObjectId
from bson.errors import InvalidId
from girder.api import access
from girder.api.describe import Description, autoDescribeRoute
from girder.api.rest import (
    Resource,
    filtermodel,
    getApiUrl,
    setResponseHeader,
)
from girder.constants import AccessType, SortDir, TokenScope
from girder.exceptions import GirderException, RestException
from girder.models.item import Item
from girder.utility.progress import noProgress
from girder_sample_tracker.models.sample import Sample

from ..lib.igsn_client import IGSNServiceError, get_client
from ..lib.igsn_vocab import get_vocabularies
from ..lib.orcid import get_orcid_headers, get_orcid_provider
from ..models.deposition import Deposition as DepositionModel
from ..models.entry import FormEntry as EntryModel
from ..settings import PluginSettings
from ..worker_plugin.amdee import register_deposition_with_aimd
from ..worker_plugin.igsn_registry import publish_deposition

logger = logging.getLogger(__name__)


def next_batch_indices(deposition, count):
    """Pick ``count`` free numeric child indices for ``deposition``.

    In remote mode the registry owns the namespace under a parent and picks
    them, which is the only correct answer once a parent minted on one instance
    can take children on another.

    In local mode this falls back to scanning this instance's own depositions --
    the original behavior, and safe only while a single instance owns the
    parent.
    """
    client = get_client()
    if client is not None:
        records = client.allocate_children(deposition["igsn"], count=count)
        return [record["igsn"][len(deposition["igsn"]) + 1 :] for record in records]

    existing = DepositionModel().find(
        {"igsn": {"$regex": f"^{deposition['igsn']}-(\\d+)$"}}
    )
    max_batch = 0
    for batch_deposition in existing:
        max_batch = max(max_batch, int(batch_deposition["igsn"].split("-")[-1]))
    return [f"{max_batch + 1 + i:03d}" for i in range(count)]


class Deposition(Resource):
    def __init__(self):
        super(Deposition, self).__init__()
        self.resourceName = "deposition"
        self.route("GET", (), self.list_deposition)
        self.route("POST", (), self.create_deposition)
        self.route("GET", ("autocomplete",), self.autocomplete)
        self.route("GET", ("settings",), self.get_settings)
        self.route("POST", ("relation",), self.update_deposition_relations)
        self.route("DELETE", (":id",), self.delete_deposition)
        self.route("GET", (":id",), self.get_deposition)
        self.route("PUT", (":id",), self.update_deposition)
        self.route("GET", (":id", "access"), self.get_deposition_access)
        self.route("GET", (":id", "assets"), self.get_deposition_assets)
        self.route("PUT", (":id", "access"), self.update_deposition_access)
        self.route("PUT", (":id", "task"), self.submit_deposition_task)
        self.route("POST", (":id", "split"), self.create_child_deposition)

    @access.public(scope=TokenScope.DATA_READ)
    @autoDescribeRoute(
        Description("List all depositions.")
        .notes(
            "igsn and igsnPrefix answer different questions -- one record, or "
            "a record and every batch child under it -- so passing both is "
            "rejected rather than resolved in favour of one. topLevel and "
            "parentId narrow any of the other filters to one level of the "
            "batch tree, for clients that page through parents and expand "
            "children on demand."
        )
        .param(
            "igsn",
            "Pass to look up the one deposition with exactly this IGSN, "
            "case-insensitively. Unlike igsnPrefix this does not match the "
            "IGSN's batch children.",
            required=False,
            dataType="string",
            strip=True,
        )
        .param(
            "igsnPrefix",
            "Pass to lookup a form by exact IGSN prefix match.",
            required=False,
            dataType="string",
        )
        .param(
            "sampleId",
            "Pass to lookup a form by exact sample tracker ID match.",
            required=False,
            dataType="string",
        )
        .param(
            "q",
            "The query to search for on selected fields (title, igsn, alternateIdentifier)",
            required=False,
            dataType="string",
        )
        .param(
            "level",
            "The minimum access level to filter the forms by",
            dataType="integer",
            required=False,
            default=AccessType.READ,
            enum=[AccessType.NONE, AccessType.READ, AccessType.WRITE, AccessType.ADMIN],
        )
        .param(
            "topLevel",
            "Only list depositions with no parent the user can see at the "
            "requested level: true roots, plus children whose parent was "
            "deleted or is not shared with the user. Together with parentId "
            "this reaches every deposition the user can see exactly once.",
            required=False,
            dataType="boolean",
            default=False,
        )
        .param(
            "parentId",
            "Only list the direct children of this deposition.",
            required=False,
            dataType="string",
        )
        .param(
            "childCount",
            "Add childCount to every result: the number of its direct "
            "children the user can see at the requested level.",
            required=False,
            dataType="boolean",
            default=False,
        )
        .pagingParams(defaultSort="igsn", defaultSortDir=SortDir.ASCENDING)
    )
    @filtermodel(model="deposition", plugin="jsonforms", addFields={"childCount"})
    def list_deposition(
        self,
        igsn,
        igsnPrefix,
        sampleId,
        q,
        level,
        topLevel,
        parentId,
        childCount,
        limit,
        offset,
        sort,
    ):
        user = self.getCurrentUser()
        if igsn is not None and igsnPrefix is not None:
            raise RestException(
                "Pass igsn for one exact record or igsnPrefix for a prefix "
                "match, not both."
            )
        if topLevel and parentId is not None:
            raise RestException("Pass topLevel or parentId, not both.")
        if parentId is not None:
            try:
                parentId = ObjectId(parentId)
            except InvalidId:
                raise RestException(f"Invalid parentId: {parentId}")

        query = {}
        if sampleId is not None:
            try:
                sample = Sample().load(
                    sampleId,
                    user=user,
                    level=AccessType.READ,
                    exc=True,
                )
            except Exception:
                return []
            query["sampleId"] = sample["_id"]
        elif igsn is not None:
            # IGSNs are stored upper-case, and a scanner reads whatever is
            # printed on the label, so match on the normalized form.
            query["igsn"] = igsn.upper()
        elif igsnPrefix is not None:
            query["igsn"] = re.compile(f"^{igsnPrefix}.*$")
        elif q:
            # Not ``is not None``: a client clearing its filter sends ``q=``,
            # and three empty regexes match everything yet still cost a scan.
            query["$or"] = [
                {"metadata.titles.title": {"$regex": q, "$options": "i"}},
                {"igsn": {"$regex": q, "$options": "i"}},
                {
                    "metadata.alternateIdentifiers.alternateIdentifier": {
                        "$regex": q,
                        "$options": "i",
                    }
                },
            ]
        if topLevel:
            query = {"$and": [query, self._top_level_clause(query, user, level)]}
        elif parentId is not None:
            query["parentId"] = parentId

        cursor = DepositionModel().findWithPermissions(
            query=query,
            offset=offset,
            limit=limit,
            sort=sort,
            user=user,
            # sampleId is not excluded here: Deposition.filter() already nulls
            # it for a reader who cannot read the sample, and stripping it
            # only forced a second request out of every caller that needs the
            # sample behind an IGSN. relatedIdentifiers stays excluded --
            # visible_metadata guards a different thing.
            fields={
                "metadata.relatedIdentifiers": 0,
            },
            level=level,
        )
        if not childCount:
            return cursor
        # filtermodel only sets the total-count header for a cursor, and the
        # web client's page jump relies on it.
        setResponseHeader("Girder-Total-Count", cursor.count())
        depositions = list(cursor)
        counts = self._child_counts([d["_id"] for d in depositions], user, level)
        for deposition in depositions:
            deposition["childCount"] = counts.get(deposition["_id"], 0)
        return depositions

    @staticmethod
    def _top_level_clause(query, user, level):
        """Match depositions matching ``query`` whose parent this listing omits.

        That is a parent that does not exist (only drafts can be deleted, but
        deleting one leaves its children), that ``user`` cannot see at
        ``level`` -- e.g. a child the user created, and so owns, under a
        parent they can only write -- or that does not match ``query`` itself.
        A plain ``parentId: None`` would leave all of those unreachable, since
        they could only be found by expanding a parent that is never listed.

        Resolved up front with two indexed queries rather than a $lookup per
        candidate, which on a few thousand depositions cost ~0.35s per page.
        On production data (Nov 2026) the pair takes 10-25ms, and the ``$in``
        list is bounded by the number of distinct parents, not children.
        """
        model = DepositionModel()
        parent_ids = [
            row["_id"]
            for row in model.findWithPermissions(
                query={"$and": [query, {"parentId": {"$ne": None}}]},
                user=user,
                level=level,
                pipeline=[{"$group": {"_id": "$parentId"}}],
            )
        ]
        visible = {
            parent["_id"]
            for parent in model.findWithPermissions(
                query={"$and": [query, {"_id": {"$in": parent_ids}}]},
                user=user,
                level=level,
                fields={"_id": 1},
            )
        }
        hidden = [pid for pid in parent_ids if pid not in visible]
        return {"$or": [{"parentId": None}, {"parentId": {"$in": hidden}}]}

    @staticmethod
    def _child_counts(parent_ids, user, level):
        """Count each parent's direct children visible to ``user`` at ``level``.

        Goes through findWithPermissions, as listing the children with
        parentId does, so a badge always agrees with what expanding returns.
        """
        if not parent_ids:
            return {}
        return {
            row["_id"]: row["n"]
            for row in DepositionModel().findWithPermissions(
                query={"parentId": {"$in": parent_ids}},
                user=user,
                level=level,
                pipeline=[{"$group": {"_id": "$parentId", "n": {"$sum": 1}}}],
            )
        }

    @access.public
    @autoDescribeRoute(Description("Get the settings for the depositions"))
    def get_settings(self):
        # Sourced from the central registry in remote mode so the form dropdowns
        # offer exactly the prefixes the registry will accept; falls back to the
        # local settings otherwise.
        vocabularies = get_vocabularies()
        return {
            "igsn_institutions": vocabularies["institutions"],
            "igsn_materials": vocabularies["materials"],
        }

    @access.public(scope=TokenScope.DATA_READ)
    @autoDescribeRoute(
        Description("Get a single deposition").modelParam(
            "id",
            model=DepositionModel,
            plugin="jsonforms",
            paramType="path",
            required=True,
            level=AccessType.READ,
        )
    )
    @filtermodel(model="deposition", plugin="jsonforms")
    def get_deposition(self, deposition):
        assets_folder = DepositionModel()._get_assets_folder(deposition)
        image = Item().findOne(
            {"folderId": assets_folder["_id"], "meta.type": "deposition_image"},
            sort=[("created", SortDir.DESCENDING)],
        )
        if image:
            deposition["imageId"] = image["_id"]
        return deposition

    @access.user
    @autoDescribeRoute(
        Description("Create a new deposition")
        .param("prefix", "The prefix for IGSN", required=True, dataType="string")
        .param(
            "track",
            "Create a sample tracker for IGSN",
            required=False,
            dataType="boolean",
            default=False,
        )
        .jsonParam(
            "metadata",
            "JSON object with Datacite fields",
            requireObject=True,
            required=True,
        )
        .modelParam(
            "parentId",
            "The parent deposition ID.",
            model=DepositionModel,
            destName="parent",
            required=False,
            paramType="query",
            level=AccessType.WRITE,
        )
        .param(
            "batch",
            "The number of subsamples to create in the deposition",
            required=False,
            dataType="integer",
            default=0,
        )
    )
    @filtermodel(model="deposition", plugin="jsonforms")
    def create_deposition(self, prefix, track, metadata, parent, batch):
        # Logic to create a new deposition
        return DepositionModel().create_deposition(
            metadata,
            self.getCurrentUser(),
            prefix=prefix,
            track=track,
            parent=parent,
            batch=batch,
        )

    @access.user
    @autoDescribeRoute(
        Description("Create a child deposition from an existing one")
        .modelParam(
            "id",
            model=DepositionModel,
            plugin="jsonforms",
            paramType="path",
            required=True,
            level=AccessType.WRITE,
        )
        .param("suffix", "The suffix for IGSN", required=False, dataType="string")
        .param(
            "track",
            "Create a sample tracker for IGSN",
            required=False,
            dataType="boolean",
            default=False,
        )
        .param(
            "batch",
            "The number of subsamples to create in the deposition",
            required=False,
            dataType="integer",
            default=0,
        )
        .jsonParam(
            "metadata",
            "JSON object with Datacite fields for the child deposition",
            requireObject=True,
            required=False,
        )
    )
    @filtermodel(model="deposition", plugin="jsonforms")
    def create_child_deposition(self, deposition, suffix, track, batch, metadata):
        if suffix and batch > 0:
            raise RestException("Cannot specify both suffix and batch parameters.")
        if not (suffix or batch > 0):
            raise RestException("Must specify either suffix or batch parameter.")
        # check if suffix is valid (non empty and alphanumeric)
        if suffix:
            if not re.match(r"^[a-zA-Z0-9]+$", suffix):
                raise RestException("Suffix must be a non-empty alphanumeric string.")
            new_igsn = f"{deposition['igsn']}-{suffix}"
            if DepositionModel().findOne({"igsn": new_igsn}):
                raise RestException(f"Deposition with IGSN {new_igsn} already exists.")

        local_identifier = DepositionModel().local_identifier(deposition["metadata"])
        # next_batch_indices registers the indices with the registry when this
        # instance is in remote mode, so create_batch must not register them
        # again.
        registered = False
        if batch > 0:
            indices = []
            for batch_suffix in next_batch_indices(deposition, batch):
                indices.append(
                    (
                        batch_suffix,
                        f"{local_identifier}-{batch_suffix}"
                        if local_identifier
                        else None,
                    )
                )
            registered = get_client() is not None
        else:
            indices = [
                (suffix, f"{local_identifier}-{suffix}" if local_identifier else None)
            ]
        # Is not saved, but that's what's checked
        deposition.update(
            {
                "created:": datetime.datetime.now(datetime.UTC),
                "creatorId": self.getCurrentUser()["_id"],
                "updated": datetime.datetime.now(datetime.UTC),
                "track": track,
            }
        )
        try:
            result = DepositionModel().create_batch(
                deposition, indices, already_registered=registered
            )
        except pymongo.errors.BulkWriteError as e:
            raise RestException(f"Error creating child depositions: {e.details}")
        except IGSNServiceError as e:
            # Re-raised only to name the operation; ``e`` already carries the
            # registry's reason and the status it should surface as.
            raise RestException(
                f"IGSN registry rejected the batch: {e.detail or e}", code=e.code
            )
        return DepositionModel().load(
            result.inserted_ids[0], user=self.getCurrentUser()
        )

    @access.public
    @autoDescribeRoute(
        Description("Update an existing deposition")
        .modelParam(
            "id",
            model=DepositionModel,
            plugin="jsonforms",
            paramType="path",
            required=True,
            level=AccessType.WRITE,
        )
        .param("sampleId", "The sample tracker to associate with IGSN", required=False)
        .jsonParam(
            "metadata",
            "JSON object with Datacite fields",
            requireObject=True,
            required=True,
        )
    )
    def update_deposition(self, deposition, sampleId, metadata):
        if sampleId is None:
            sampleId = deposition["sampleId"]

        # Logic to update an existing deposition
        return DepositionModel().update_deposition(
            deposition, metadata, sampleId, user=self.getCurrentUser()
        )

    @access.user(scope=TokenScope.DATA_OWN)
    @autoDescribeRoute(
        Description("Get the access control list for a deposition").modelParam(
            "id",
            "The ID of the deposition",
            model=DepositionModel,
            level=AccessType.ADMIN,
        )
    )
    def get_deposition_access(self, deposition):
        return DepositionModel().getFullAccessList(deposition)

    @access.user(scope=TokenScope.DATA_OWN)
    @autoDescribeRoute(
        Description("Update the access control list for a deposition")
        .modelParam(
            "id", "The ID of the form", model=DepositionModel, level=AccessType.ADMIN
        )
        .jsonParam(
            "access", "The JSON-encoded access control list.", requireObject=True
        )
        .jsonParam(
            "publicFlags",
            "JSON list of public access flags.",
            requireArray=True,
            required=False,
        )
        .param(
            "public",
            "Whether the form should be publicly visible.",
            dataType="boolean",
            required=False,
        )
        .errorResponse("ID was invalid.")
        .errorResponse("Admin access was denied for the form.", 403)
    )
    def update_deposition_access(self, deposition, access, publicFlags, public):
        user = self.getCurrentUser()
        DepositionModel().setAccessList(
            deposition,
            access,
            save=True,
            recurse=True,
            user=user,
            progress=noProgress,
            setPublic=public,
            publicFlags=publicFlags,
        )

    @access.user(scope=TokenScope.DATA_WRITE)
    @autoDescribeRoute(
        Description("Update the relations of depositions")
        .jsonParam(
            "depositionIds",
            "List of deposition IDs to update.",
            requireArray=True,
            paramType="body",
            required=True,
        )
        .modelParam(
            "entryId",
            "The form entry being (un)linked to.",
            model=EntryModel,
            destName="entry",
            required=True,
            paramType="query",
            level=AccessType.READ,
        )
        .param(
            "action",
            "The action to perform: add (1) or remove (-1).",
            required=False,
            enum=[-1, 1],
            dataType="integer",
            default=1,
        )
    )
    def update_deposition_relations(self, depositionIds, entry, action):
        print(depositionIds, entry, action)
        user = self.getCurrentUser()
        try:
            api_url = getApiUrl()
        except GirderException:
            api_url = "/api/v1"
        relatedIdentifier = {
            "relationType": "HasMetadata",
            "relatedIdentifier": "/".join((api_url, "entry", str(entry["_id"]))),
            "relatedIdentifierType": "URL",
            "relatedMetadataScheme": "/".join(
                (api_url, "form", str(entry["formId"]), "schema")
            ),
        }

        # Validate all deposition IDs first
        ids = [
            DepositionModel().load(
                depositionId, user=user, level=AccessType.WRITE, exc=True
            )["_id"]
            for depositionId in depositionIds
        ]

        op = "$pull" if action == -1 else "$addToSet"
        DepositionModel().collection.update_many(
            {"_id": {"$in": ids}},
            {op: {"metadata.relatedIdentifiers": relatedIdentifier}},
        )

        # Raw collection write, so save() never ran and the registry has no idea
        # the metadata changed.
        DepositionModel().queue_registry_sync(ids)

        return True

    @access.public
    @autoDescribeRoute(
        Description("Autocomplete ORCID")
        .param("query", "The query to search for", required=True, dataType="string")
        .param(
            "limit",
            "The maximum number of results to return",
            required=False,
            dataType="integer",
            default=10,
        )
    )
    def autocomplete(self, query, limit):
        provider = get_orcid_provider()
        if provider is None:
            raise RestException("ORCID not set up")

        path = (
            "expanded-search/?q="
            + urllib.parse.quote(query)
            + f"&start=0&rows={limit}"
        )
        url = provider._API_USER_URL.format(orcid="", path=path)
        response = requests.get(
            url,
            headers=get_orcid_headers(provider),
        )
        if (
            response.status_code != 200
            or "expanded-result" not in response.json()
            or not response.json()["expanded-result"]
        ):
            return []

        def get_last_inst(institutions):
            if institutions:
                return institutions[-1]
            else:
                return ""

        return [
            {
                "value": i + 1,
                "text": (
                    f"{_['family-names']}, {_['given-names']} "
                    f"({_['orcid-id']}) - {get_last_inst(_['institution-name'])}"
                ),
            }
            for i, _ in enumerate(response.json()["expanded-result"])
        ]

    @access.user(scope=TokenScope.DATA_READ)
    @autoDescribeRoute(
        Description("Submit a deposition task")
        .modelParam(
            "id",
            model=DepositionModel,
            plugin="jsonforms",
            paramType="path",
            required=True,
            level=AccessType.READ,
        )
        .param(
            "action",
            "The action to perform: register_aimd, publish, or sync.",
            required=True,
            enum=["register_aimd", "publish", "sync"],
            dataType="string",
        )
        .param(
            "target",
            "For 'publish': the DataCite state to reach.",
            required=False,
            enum=["registered", "findable"],
            default="findable",
            dataType="string",
        )
        .param(
            "recurse",
            "For 'publish': also publish this deposition's batch children.",
            required=False,
            dataType="boolean",
            default=False,
        )
    )
    @filtermodel(model="job", plugin="jobs")
    def submit_deposition_task(self, deposition, action, target, recurse):
        if action == "register_aimd":
            task = register_deposition_with_aimd.delay(
                [{"_id": str(deposition["_id"]), "igsn": deposition["igsn"]}],
                girder_job_title=f"Registering {deposition['igsn']} with AIMD portal",
            )
        elif action in ("publish", "sync"):
            if get_client() is None:
                raise RestException(
                    "Publication is handled by the central IGSN registry, which "
                    "is not configured on this instance "
                    f"({PluginSettings.IGSN_SERVICE_URL} is unset)."
                )
            # Publishing a DOI is not reversible, so require an explicit grant
            # rather than plain write access on the deposition.
            if action == "publish":
                DepositionModel().requireAccessFlags(
                    deposition,
                    user=self.getCurrentUser(),
                    flags="jsonforms.publish_igsn",
                )
                # And the record has to be public already. Syncing metadata is
                # exempt: it is reversible and sends only the public projection.
                DepositionModel().require_publishable(deposition, recurse=recurse)
            task = publish_deposition.delay(
                str(deposition["_id"]),
                target=target,
                recurse=recurse,
                metadata_only=action == "sync",
                girder_job_title=(
                    f"{'Syncing' if action == 'sync' else 'Publishing'} "
                    f"{deposition['igsn']}"
                ),
            )
        else:
            raise RestException(f"Unknown action: {action}")
        return task.job

    @access.admin
    @autoDescribeRoute(
        Description("Delete a deposition").modelParam(
            "id",
            model=DepositionModel,
            plugin="jsonforms",
            paramType="path",
            required=True,
            level=AccessType.ADMIN,
        )
    )
    def delete_deposition(self, deposition):
        # Logic to delete a deposition
        if deposition["state"] != "draft":
            raise RestException("Only draft depositions can be deleted.")

        # Tell the registry the identifier is withdrawn. This tombstones it --
        # it never frees the sequence number, because an IGSN, like a DOI, must
        # not be reused: something may already reference it.
        client = get_client()
        if client is not None:
            try:
                client.revoke(deposition["igsn"])
            except IGSNServiceError as exc:
                if exc.status_code == 409:
                    raise RestException(
                        f"{deposition['igsn']} is published in the IGSN registry "
                        "and cannot be deleted."
                    )
                # A registry that can't be reached must not block the local
                # delete; reconcile will notice the orphan.
                logger.warning("Could not revoke %s: %s", deposition["igsn"], exc)

        DepositionModel().remove(deposition)

    @access.public(scope=TokenScope.DATA_READ)
    @autoDescribeRoute(
        Description("Get the assets folder associated with a deposition").modelParam(
            "id",
            model=DepositionModel,
            plugin="jsonforms",
            paramType="path",
            required=True,
            level=AccessType.READ,
        )
    )
    @filtermodel(model="folder")
    def get_deposition_assets(self, deposition):
        return DepositionModel()._get_assets_folder(deposition)
