"""A folder's projects, read from Resource Manager's hierarchy index.

Project *search* (``v3 projects:search``) is eventually consistent, and on a
mature deployment it has been seen not to return projects created in the
preceding hours, whatever the query names: the folder, the owner label, the
project id or the name. So no search form can answer "which workspaces does
this user have" right after one was made.

The legacy ``v1 projects.list`` takes a filter, and its reference says:

    NOTE: If the request filter contains a ``parent.type`` and ``parent.id``
    and the caller has the ``resourcemanager.projects.list`` permission on the
    parent, the results will be drawn from an alternate index which provides
    more consistent results. In future versions of this API, this List method
    will be split into List and Search to properly capture the behavioral
    difference.

    -- cloud.google.com/resource-manager/reference/rest/v1/projects/list

and, under the filter parameter:

    NOTE: To perform a by-parent query (eg., what projects are directly in a
    Folder), the caller must have the ``resourcemanager.projects.list``
    permission on the parent and the filter must contain both a
    ``parent.type`` and a ``parent.id`` restriction (example:
    "parent.type:folder parent.id:123"). In this case an alternate search
    index is used which provides more consistent results.

So a filter that names the folder reads the hierarchy, and a label term in the
same filter narrows it there. Measured against a mature deployment:

- the parent restriction scopes the answer and the label term narrows it
  within that scope: parent alone returned every project in the folder, parent
  plus an owner label returned only that owner's, none of them outside the
  folder. The reference's "If multiple fields are included in a filter query,
  the query will return results that match any of the fields" does not make
  the parent restriction one alternative among several.
- the same label term *without* the parent restriction returned nothing for
  projects minutes old: the parent restriction is what reaches the fresh
  index.
- the server pages over the folder's projects rather than over the matches, so
  a page token comes back whenever the folder holds more projects than the
  page, however few match: pages must be followed to the end. A page of
  ``PAGE_SIZE`` answered a folder of several hundred projects in one page;
  smaller pages cost a round trip each for the same answer.
- the label term matches the whole value and ignores case, and a trailing
  ``*`` makes it a prefix match, so a caller cannot be trusted to the filter
  alone: the exact comparison belongs with the caller, on what comes back.
- a filter the service will not parse is a 400, and a parent the identity may
  not list is a 403. Neither is answered from the stale index, so a listing
  either comes from the hierarchy or fails loudly -- except for a filter that
  omits ``parent.id`` altogether, which answers from the global index and
  returns projects from outside the folder. This module always sends both
  parent terms, and the caller checks the parent of what comes back.

Called over HTTP with an authorised session from ``google-auth``, which is
already a dependency, as is ``requests`` underneath it: there is no v1 surface
on the ``google-cloud-resource-manager`` client the rest of the app uses, and
no new dependency is added here.
"""

from dataclasses import dataclass
from typing import Optional

from google.auth.transport.requests import AuthorizedSession

PROJECTS_URL = "https://cloudresourcemanager.googleapis.com/v1/projects"

# The method accepts cloud-platform or cloud-platform.read-only; this module
# only lists, so it asks for the read-only one.
READ_ONLY_SCOPE = "https://www.googleapis.com/auth/cloud-platform.read-only"

# Large enough that a folder of several hundred projects is one page (measured;
# the service serves fewer than asked whenever it chooses to, and pages are
# followed either way).
PAGE_SIZE = 1000

# One listing happens inside a web request, so it cannot wait long, and it has
# a fallback to go to.
REQUEST_TIMEOUT_SECONDS = 10
CONNECT_TIMEOUT_SECONDS = 3

# A page token that never clears would loop; this is far above the number of
# pages any configured folder can need.
MAX_PAGES = 25


class ProjectListingError(Exception):
    """The hierarchy-index listing did not answer.

    Carries the HTTP status when the service gave one. It never carries the
    response body or the filter, so a listing failure can be logged without
    logging who was listing or what was asked for.
    """

    def __init__(self, reason: str, status_code: Optional[int] = None):
        self.reason = reason
        self.status_code = status_code
        super().__init__(reason)


class Labels(dict):
    """Labels that answer "" for a key they do not hold.

    The protobuf map on a v3 project does that, and code that reads
    ``labels["region"]`` on a listed project relies on it; a plain dict would
    raise instead, so an adapted project has to behave the same way.
    """

    def __missing__(self, key):
        return ""


@dataclass(frozen=True)
class ListedProject:
    """One project, in the shape a v3 listing hands the rest of the app.

    ``name`` is the project's resource name, ``projects/<number>``, which is
    what the billing read takes -- not the v1 body's ``name``, which is the
    display name. ``parent`` is ``folders/<id>`` (or ``organizations/<id>``),
    as a v3 project's is. ``state`` is the lifecycle state as a plain string;
    the app reads it as ``getattr(state, "name", str(state))``, which gives
    the string itself.
    """

    project_id: str
    name: str
    parent: str
    labels: Labels
    state: str
    display_name: str = ""


def _parent(project: dict) -> str:
    parent = project.get("parent") or {}
    kind = str(parent.get("type") or "")
    identifier = str(parent.get("id") or "")
    return f"{kind}s/{identifier}" if kind and identifier else ""


def _adapt(project: dict) -> ListedProject:
    """One v1 project body as a ``ListedProject``.

    A body missing the project id or number is not usable -- the id names the
    workspace and the number builds the resource name the billing read takes
    -- so it ends the listing rather than being dropped: an answer that is
    quietly short of a workspace is the fault this module exists to fix.
    """
    project_id = str(project.get("projectId") or "")
    number = str(project.get("projectNumber") or "")
    if not project_id or not number:
        raise ProjectListingError("a project without an id or a number")
    return ListedProject(
        project_id=project_id,
        name=f"projects/{number}",
        parent=_parent(project),
        labels=Labels(project.get("labels") or {}),
        state=str(project.get("lifecycleState") or ""),
        display_name=str(project.get("name") or ""),
    )


def _build_filter(folder_id: str, label: Optional[tuple] = None) -> str:
    terms = ["parent.type:folder", f"parent.id:{folder_id}"]
    if label:
        key, value = label
        terms.append(f"labels.{key}:{value}")
    return " ".join(terms)


class ResourceManagerV1Client:
    """Lists a folder's projects from the hierarchy index.

    One session per process, as the app's other Google clients are one client
    per process. The session adds the credentials' token and refreshes it;
    nothing here mutates the session, so concurrent requests only share its
    connection pool.
    """

    def __init__(self, credentials):
        self._session = AuthorizedSession(credentials.with_scopes([READ_ONLY_SCOPE]))

    def list_projects_in_folder(
        self, folder_id: str, label: Optional[tuple] = None
    ) -> list:
        """Every project the folder holds directly, in any lifecycle state.

        ``label`` is an optional ``(key, value)`` the filter narrows on. The
        caller still has to apply its own conditions to the answer: the label
        term is case-insensitive and takes a trailing ``*`` as a prefix, the
        state is not filtered here, and the parent of each project is worth
        checking because a filter that lost its parent restriction would
        answer from the global index.
        """
        projects = []
        page_token = None
        for _ in range(MAX_PAGES):
            parameters = {
                "filter": _build_filter(folder_id, label),
                "pageSize": PAGE_SIZE,
            }
            if page_token:
                parameters["pageToken"] = page_token
            body = self._page(parameters)
            projects.extend(_adapt(entry) for entry in _entries(body))
            page_token = body.get("nextPageToken")
            if not page_token:
                return projects
        raise ProjectListingError("the listing did not reach a last page")

    def _page(self, parameters: dict) -> dict:
        try:
            response = self._session.get(
                PROJECTS_URL,
                params=parameters,
                timeout=(CONNECT_TIMEOUT_SECONDS, REQUEST_TIMEOUT_SECONDS),
            )
        except Exception as error:
            raise ProjectListingError(type(error).__name__) from error
        if response.status_code != 200:
            raise ProjectListingError(
                "the service refused the listing", status_code=response.status_code
            )
        try:
            body = response.json()
        except ValueError as error:
            raise ProjectListingError("the answer was not JSON") from error
        if not isinstance(body, dict):
            raise ProjectListingError("the answer was not an object")
        return body


def _entries(body: dict) -> list:
    entries = body.get("projects") or []
    if not isinstance(entries, list) or not all(
        isinstance(entry, dict) for entry in entries
    ):
        raise ProjectListingError("the answer did not hold a list of projects")
    return entries
