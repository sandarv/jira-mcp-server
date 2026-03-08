"""
MCP server for JIRA integration with Claude Code.

Provides tools for creating, reading, updating, and querying JIRA stories
and epics. Designed to run as a stdio MCP server that Claude Code starts
automatically.

Required environment variables:
    JIRA_BASE_URL   - Base URL of the JIRA instance (e.g. https://jira.company.com)
    JIRA_API_TOKEN  - Personal Access Token (PAT) for JIRA Server/Data Center

Optional environment variables:
    JIRA_USERNAME            - Your JIRA username (used as default for assignee/query tools)
    JIRA_DEFAULT_PROJECT     - Default project key/name if set_jira_project is not called
    JIRA_DEFAULT_BOARD       - Default board name for sprint tools when board_name is omitted
    JIRA_DEFAULT_TEMPO_TEAM  - Default Tempo team for team-based tools when team_name is omitted
"""

import json
import logging
import os

import requests as http_requests
from dotenv import load_dotenv
from jira import JIRA
from mcp.server.fastmcp import FastMCP

load_dotenv()

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Custom field IDs (specific to your JIRA instance — adjust if needed)
# ---------------------------------------------------------------------------
EPIC_LINK_FIELD = "customfield_10006"
TEMPO_TEAM_FIELD = "customfield_10703"
ACCEPTANCE_CRITERIA_FIELD = "customfield_12200"

PRIORITY_ORDER = ["Blocker", "Critical", "Major", "Minor", "Trivial", "Unassigned"]

# ---------------------------------------------------------------------------
# Session state
# ---------------------------------------------------------------------------
_project_key: str | None = None
_resolved_board: dict | None = None
_resolved_tempo_team: dict | None = None

# ---------------------------------------------------------------------------
# JIRA client helpers
# ---------------------------------------------------------------------------


def _get_jira_client() -> JIRA:
  """Create and return an authenticated JIRA client using PAT auth."""
  base_url = os.getenv("JIRA_BASE_URL")
  token = os.getenv("JIRA_API_TOKEN")
  if not base_url:
    raise ValueError("JIRA_BASE_URL environment variable is not set.")
  if not token:
    raise ValueError("JIRA_API_TOKEN environment variable is not set.")
  return JIRA(server=base_url, token_auth=token)


def _get_tempo_team_by_name(jira: JIRA, team_name: str) -> dict:
  """Look up a Tempo team by name via the Tempo Teams REST API."""
  base_url = jira.server_url.rstrip("/")
  token = os.getenv("JIRA_API_TOKEN")
  headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

  response = http_requests.get(f"{base_url}/rest/tempo-teams/1/team", headers=headers)
  response.raise_for_status()
  teams = response.json()

  needle = team_name.lower()
  exact = [t for t in teams if t.get("name", "").lower() == needle]
  if exact:
    return exact[0]

  partial = [t for t in teams if needle in t.get("name", "").lower()]
  if not partial:
    raise ValueError(f"No Tempo team found matching '{team_name}'. Check the team name and try again.")
  if len(partial) > 1:
    names = ", ".join(f"'{t['name']}'" for t in partial)
    raise ValueError(f"Multiple Tempo teams match '{team_name}': {names}. Please be more specific.")
  return partial[0]


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _priority_rank(priority: str | None) -> int:
  if priority is None:
    return len(PRIORITY_ORDER)
  try:
    return PRIORITY_ORDER.index(priority)
  except ValueError:
    return len(PRIORITY_ORDER)


def _story_has_blockers(issue) -> bool:
  for link in getattr(issue.fields, "issuelinks", []) or []:
    link_type = getattr(link, "type", None)
    if (
      link_type
      and getattr(link_type, "inward", "").lower() == "is blocked by"
      and hasattr(link, "inwardIssue")
    ):
      return True
  return False


def _build_story(issue, base_url: str, sprint_name: str | None = None) -> dict:
  fields = issue.fields
  assignee = None
  if fields.assignee:
    assignee = getattr(fields.assignee, "displayName", None) or getattr(
      fields.assignee, "name", None
    )
  priority = getattr(fields.priority, "name", None) if fields.priority else None
  epic_id = getattr(fields, EPIC_LINK_FIELD, None)
  return {
    "id": issue.id,
    "key": issue.key,
    "summary": fields.summary,
    "status": fields.status.name,
    "assignee": assignee,
    "priority": priority,
    "epic_id": epic_id,
    "sprint": sprint_name,
    "has_blockers": _story_has_blockers(issue),
    "url": f"{base_url.rstrip('/')}/browse/{issue.key}",
  }


def _get_env_default(name: str) -> str | None:
  value = os.getenv(name)
  if value is None:
    return None
  value = value.strip()
  return value if value else None


def _resolve_project_key(jira: JIRA) -> str:
  global _project_key
  if _project_key:
    return _project_key

  default_project = _get_env_default("JIRA_DEFAULT_PROJECT")
  if not default_project:
    raise ValueError(
      "No JIRA project set. Use the 'set_jira_project' tool first or set JIRA_DEFAULT_PROJECT."
    )

  try:
    project = jira.project(default_project)
    _project_key = project.key
    return _project_key
  except Exception:
    all_projects = jira.projects()
    needle = default_project.lower()
    matches = [project for project in all_projects if needle in project.name.lower()]

    if not matches:
      raise ValueError(
        f"JIRA default project '{default_project}' not found. "
        "Update JIRA_DEFAULT_PROJECT or call set_jira_project."
      )
    if len(matches) > 1:
      candidates = ", ".join(f"{project.key} ({project.name})" for project in matches)
      raise ValueError(
        f"JIRA default project '{default_project}' is ambiguous: {candidates}. "
        "Use a more specific JIRA_DEFAULT_PROJECT or call set_jira_project."
      )

    _project_key = matches[0].key
    return _project_key


def _resolve_board(jira: JIRA, board_name: str | None) -> dict:
  global _resolved_board
  effective_board = board_name or _get_env_default("JIRA_DEFAULT_BOARD")
  if not effective_board:
    raise ValueError(
      "No board identifier provided. Pass board_name or set JIRA_DEFAULT_BOARD."
    )

  cache_key = effective_board.lower()
  if _resolved_board and _resolved_board["cache_key"] == cache_key:
    return _resolved_board

  board = None
  if effective_board.isdigit():
    target_id = int(effective_board)
    start_at = 0
    page_size = 50
    while True:
      boards_page = jira.boards(startAt=start_at, maxResults=page_size)
      if not boards_page:
        break
      board = next((candidate for candidate in boards_page if int(candidate.id) == target_id), None)
      if board:
        break
      if len(boards_page) < page_size:
        break
      start_at += len(boards_page)
    if not board:
      raise ValueError(f"No JIRA board found with ID '{effective_board}'.")
  else:
    boards = jira.boards(name=effective_board)
    if not boards:
      raise ValueError(
        f"No JIRA sprint board found with name '{effective_board}'. "
        "Please ensure the board exists and try again."
      )
    if len(boards) > 1:
      candidates = "\n".join(f"  ID: {b.id}, Name: {b.name}" for b in boards)
      raise ValueError(
        f"Multiple boards match '{effective_board}'. "
        f"Please specify which board you mean:\n{candidates}"
      )
    board = boards[0]

  _resolved_board = {"id": board.id, "name": board.name, "cache_key": cache_key}
  return _resolved_board


def _resolve_tempo_team(jira: JIRA, team_name: str | None) -> dict:
  global _resolved_tempo_team
  effective_team_name = team_name or _get_env_default("JIRA_DEFAULT_TEMPO_TEAM")
  if not effective_team_name:
    raise ValueError(
      "No Tempo team provided. Pass team_name or set JIRA_DEFAULT_TEMPO_TEAM."
    )

  if (
    _resolved_tempo_team
    and _resolved_tempo_team.get("name", "").lower() == effective_team_name.lower()
  ):
    return _resolved_tempo_team

  tempo_team = _get_tempo_team_by_name(jira, effective_team_name)
  _resolved_tempo_team = tempo_team
  return tempo_team


# ---------------------------------------------------------------------------
# MCP Server
# ---------------------------------------------------------------------------

mcp = FastMCP(
  "jira",
  instructions=(
    "JIRA integration tools for managing stories, epics, sprints, and backlogs. "
    "Call set_jira_project with your project key or name, or set JIRA_DEFAULT_PROJECT. "
    "You can also set JIRA_DEFAULT_BOARD and JIRA_DEFAULT_TEMPO_TEAM to avoid passing "
    "board/team names on every call."
  ),
)


@mcp.tool()
def set_jira_project(project_name_or_key: str) -> str:
  """
  Resolve a JIRA project name or key and set it as the active project for this session.

  Accepts either an exact project key (e.g. "MYPROJ") or a full/partial project name.
  Call this before using tools that need a project context.

  Args:
      project_name_or_key: A JIRA project key or project name (full or partial).
  """
  global _project_key
  jira = _get_jira_client()

  try:
    project = jira.project(project_name_or_key)
    _project_key = project.key
    return f"JIRA project set to '{project.name}' (key: {project.key})."
  except Exception:
    pass

  all_projects = jira.projects()
  needle = project_name_or_key.lower()
  matches = [p for p in all_projects if needle in p.name.lower()]

  if not matches:
    raise ValueError(
      f"JIRA project '{project_name_or_key}' not found. Check the project key/name and try again."
    )

  if len(matches) > 1:
    candidates = "\n".join(f"  {p.key}: {p.name}" for p in matches)
    return f"Multiple projects match '{project_name_or_key}'. Please specify one of:\n{candidates}"

  _project_key = matches[0].key
  return f"JIRA project set to '{matches[0].name}' (key: {matches[0].key})."


@mcp.tool()
def create_jira_story(
  title: str,
  description: str,
  acceptance_criteria: str,
  epic_id: str,
  team_name: str | None = None,
) -> str:
  """
  Create a new JIRA story under the specified epic and team.

  The acceptance_criteria field supports multiple lines — each non-empty line
  becomes a checklist item in JIRA.

  Args:
      title: Concise, descriptive story title.
      description: Detailed description of the work to be done.
      acceptance_criteria: Conditions for story completion (one per line).
      team_name: The Tempo team name the story belongs to. Uses JIRA_DEFAULT_TEMPO_TEAM if omitted.
      epic_id: The JIRA issue key of the parent epic (e.g. PROJ-123).
  """
  jira = _get_jira_client()
  project_key = _resolve_project_key(jira)

  tempo_team = _resolve_tempo_team(jira, team_name)

  checklist_items = [
    {"name": line.strip().lstrip("-* ").strip(), "checked": False}
    for line in acceptance_criteria.splitlines()
    if line.strip()
  ]

  fields = {
    "project": {"key": project_key},
    "summary": title,
    "description": description,
    "issuetype": {"name": "Story"},
    EPIC_LINK_FIELD: epic_id,
    TEMPO_TEAM_FIELD: f"{tempo_team['id']}",
    ACCEPTANCE_CRITERIA_FIELD: checklist_items,
  }

  issue = jira.create_issue(fields=fields)
  base_url = jira.server_url
  result = {
    "key": issue.key,
    "summary": title,
    "url": f"{base_url.rstrip('/')}/browse/{issue.key}",
  }
  return json.dumps(result)


@mcp.tool()
def get_jira_story_by_id(story_id: str) -> str:
  """
  Retrieve details for a specific JIRA story by its issue key.

  Args:
      story_id: The JIRA issue key (e.g. PROJ-456).
  """
  jira = _get_jira_client()
  issue = jira.issue(story_id)
  base_url = jira.server_url
  return json.dumps(_build_story(issue, base_url))


@mcp.tool()
def find_jira_epics_by_name(epic_name: str) -> str:
  """
  Search for JIRA epics whose summary contains the given name.

  Useful for resolving an epic name to its issue key before creating a story.

  Args:
      epic_name: The name (or partial name) of the epic to search for.
  """
  jira = _get_jira_client()
  project_key = _resolve_project_key(jira)
  base_url = jira.server_url

  jql = (
    f'project = "{project_key}" AND issuetype = Epic '
    f'AND summary ~ "{epic_name}" ORDER BY created DESC'
  )
  issues = jira.search_issues(jql, maxResults=10)

  epics = [
    {
      "id": issue.id,
      "key": issue.key,
      "summary": issue.fields.summary,
      "status": issue.fields.status.name,
      "url": f"{base_url.rstrip('/')}/browse/{issue.key}",
    }
    for issue in issues
  ]
  return json.dumps(epics)


@mcp.tool()
def get_jira_epic_by_id(epic_id: str) -> str:
  """
  Retrieve details for a specific JIRA epic by its issue key.

  Args:
      epic_id: The JIRA issue key of the epic (e.g. PROJ-10).
  """
  jira = _get_jira_client()
  issue = jira.issue(epic_id)
  base_url = jira.server_url

  if issue.fields.issuetype.name.lower() != "epic":
    raise ValueError(
      f"{epic_id} is not an Epic (issuetype: {issue.fields.issuetype.name}). "
      "Please provide a valid Epic ID."
    )

  result = {
    "id": issue.id,
    "key": issue.key,
    "summary": issue.fields.summary,
    "status": issue.fields.status.name,
    "url": f"{base_url.rstrip('/')}/browse/{issue.key}",
  }
  return json.dumps(result)


@mcp.tool()
def get_jira_stories_in_sprint(board_name: str | None = None) -> str:
  """
  Retrieve all open stories in the current active sprint for the specified board.

  Stories are sorted by priority (highest first). Includes blocker status for
  each story.

  Args:
      board_name: The JIRA board name whose active sprint to query. Uses JIRA_DEFAULT_BOARD if omitted.
  """
  jira = _get_jira_client()
  base_url = jira.server_url

  board = _resolve_board(jira, board_name)
  active_sprints = jira.sprints(board["id"], state="active")
  if not active_sprints:
    return json.dumps({
      "board": board["name"],
      "stories": [],
      "total": 0,
      "source": "sprint",
    })

  if len(active_sprints) > 1:
    return json.dumps({
      "board": board["name"],
      "source": "sprint",
      "error": "multiple_active_sprints",
      "message": "Multiple active sprints found. Specify a board with a single active sprint.",
      "sprints": [
        {
          "id": sprint.id,
          "name": sprint.name,
          "state": sprint.state,
          "start_date": getattr(sprint, "startDate", None),
          "end_date": getattr(sprint, "endDate", None),
        }
        for sprint in active_sprints
      ],
      "total": len(active_sprints),
    })

  sprint = active_sprints[0]
  jql = (
    f"sprint = {sprint.id} AND issuetype = Story AND status != Done "
    f"ORDER BY priority ASC, rank ASC"
  )
  issues = jira.search_issues(jql, maxResults=50)

  stories = sorted(
    [_build_story(issue, base_url, sprint.name) for issue in issues],
    key=lambda s: _priority_rank(s["priority"]),
  )
  result = {"stories": stories, "total": len(stories), "source": "sprint"}
  return json.dumps(result)


@mcp.tool()
def get_jira_stories_in_backlog(team_name: str | None = None) -> str:
  """
  Retrieve all open stories in the backlog for the specified team (not in any sprint).

  Stories are sorted by priority (highest first).

  Args:
      team_name: The Tempo team name whose backlog to query. Uses JIRA_DEFAULT_TEMPO_TEAM if omitted.
  """
  jira = _get_jira_client()
  project_key = _resolve_project_key(jira)
  base_url = jira.server_url
  effective_team = _resolve_tempo_team(jira, team_name)
  effective_team_name = effective_team.get("name", team_name)

  jql = (
    f'project = "{project_key}" AND issuetype = Story AND status != Done '
    f'AND sprint is EMPTY AND Tempo_Team = "{effective_team_name}" '
    f"ORDER BY priority ASC, rank ASC"
  )
  issues = jira.search_issues(jql, maxResults=50)

  stories = sorted(
    [_build_story(issue, base_url, sprint_name=None) for issue in issues],
    key=lambda s: _priority_rank(s["priority"]),
  )
  result = {"stories": stories, "total": len(stories), "source": "backlog"}
  return json.dumps(result)


@mcp.tool()
def update_jira_story_by_id(
  story_id: str,
  assignee: str | None = None,
  status_name: str | None = None,
  sprint_id: int | None = None,
) -> str:
  """
  Update one or more fields on an existing JIRA story.

  All update fields are optional — supply only the ones you want to change.
  When "assign to me" is requested, the assignee defaults to JIRA_USERNAME from env.

  Args:
      story_id: The JIRA issue key to update (e.g. PROJ-456).
      assignee: JIRA username to assign the story to. Use "me" to use JIRA_USERNAME from env.
      status_name: Target status name (e.g. "Development in progress").
      sprint_id: Numeric sprint ID to move the story into.
  """
  jira = _get_jira_client()
  base_url = jira.server_url
  fields_updated: list[str] = []

  if assignee == "me":
    assignee = os.getenv("JIRA_USERNAME")
    if not assignee:
      raise ValueError("JIRA_USERNAME is not set in environment.")

  if assignee:
    jira.issue(story_id).update(assignee={"name": assignee})
    fields_updated.append("assignee")

  if sprint_id is not None:
    jira.add_issues_to_sprint(sprint_id, [story_id])
    fields_updated.append("sprint")

  if status_name:
    transitions = jira.transitions(story_id)
    match = next(
      (t for t in transitions if t["name"].lower() == status_name.lower()),
      None,
    )
    if match is None:
      available = ", ".join(t["name"] for t in transitions)
      raise ValueError(
        f"No transition named '{status_name}' found for {story_id}. "
        f"Available transitions: {available}"
      )
    jira.transition_issue(story_id, match["id"])
    fields_updated.append("status")

  result = {
    "key": story_id,
    "fields_updated": fields_updated,
    "url": f"{base_url.rstrip('/')}/browse/{story_id}",
  }
  return json.dumps(result)


@mcp.tool()
def add_comment(story_id: str, comment: str) -> str:
  """
  Add a comment to a JIRA issue.

  Args:
      story_id: The JIRA issue key (e.g. PROJ-456).
      comment: The comment text to add.
  """
  jira = _get_jira_client()
  base_url = jira.server_url
  jira.add_comment(story_id, comment)
  return json.dumps({
    "key": story_id,
    "action": "comment_added",
    "url": f"{base_url.rstrip('/')}/browse/{story_id}",
  })


@mcp.tool()
def create_subtask(
  parent_id: str,
  title: str,
  description: str = "",
  assignee: str | None = None,
) -> str:
  """
  Create a subtask under a parent JIRA issue.

  Args:
      parent_id: The JIRA issue key of the parent story (e.g. PROJ-456).
      title: Summary/title of the subtask.
      description: Detailed description of the subtask.
      assignee: JIRA username to assign the subtask to.
  """
  jira = _get_jira_client()
  project_key = _resolve_project_key(jira)
  base_url = jira.server_url

  fields = {
    "project": {"key": project_key},
    "parent": {"key": parent_id},
    "summary": title,
    "description": description,
    "issuetype": {"name": "Sub-task"},
  }
  if assignee:
    fields["assignee"] = {"name": assignee}

  issue = jira.create_issue(fields=fields)
  return json.dumps({
    "key": issue.key,
    "parent": parent_id,
    "summary": title,
    "url": f"{base_url.rstrip('/')}/browse/{issue.key}",
  })


@mcp.tool()
def link_stories(
  from_issue: str,
  to_issue: str,
  link_type: str = "Blocks",
) -> str:
  """
  Create a link between two JIRA issues.

  Common link types: "Blocks" (from blocks to), "Relates" (relates to),
  "Cloners" (clones/is cloned by), "Duplicate" (duplicates/is duplicated by).

  Args:
      from_issue: The source issue key (e.g. PROJ-100).
      to_issue: The target issue key (e.g. PROJ-200).
      link_type: The link type name (default: "Blocks").
  """
  jira = _get_jira_client()
  jira.create_issue_link(link_type, from_issue, to_issue)
  return json.dumps({
    "from": from_issue,
    "to": to_issue,
    "link_type": link_type,
    "action": "link_created",
  })


@mcp.tool()
def search_stories(query: str, max_results: int = 20) -> str:
  """
  Search JIRA issues using JQL or a text query.

  If the query looks like JQL (contains operators like =, ~, AND, OR, ORDER BY),
  it is used as-is. Otherwise it is treated as a text search across the current project.

  Args:
      query: A JQL query string or plain text to search for.
      max_results: Maximum number of results to return (default 20, max 50).
  """
  jira = _get_jira_client()
  base_url = jira.server_url

  jql_keywords = ["=", "~", " AND ", " OR ", "ORDER BY", "project ", "issuetype ", "status "]
  is_jql = any(kw in query for kw in jql_keywords)

  if is_jql:
    jql = query
  else:
    project_key = _resolve_project_key(jira)
    jql = f'project = "{project_key}" AND text ~ "{query}" ORDER BY updated DESC'

  max_results = min(max_results, 50)
  issues = jira.search_issues(jql, maxResults=max_results)

  results = []
  for issue in issues:
    fields = issue.fields
    assignee = None
    if fields.assignee:
      assignee = getattr(fields.assignee, "displayName", None) or getattr(
        fields.assignee, "name", None
      )
    results.append({
      "key": issue.key,
      "summary": fields.summary,
      "status": fields.status.name,
      "assignee": assignee,
      "issuetype": fields.issuetype.name,
      "priority": getattr(fields.priority, "name", None) if fields.priority else None,
      "url": f"{base_url.rstrip('/')}/browse/{issue.key}",
    })

  return json.dumps({"results": results, "total": len(results)})


@mcp.tool()
def get_my_stories(username: str | None = None, status_filter: str | None = None) -> str:
  """
  Get all stories assigned to a specific user in the current project.

  Args:
      username: The JIRA username to look up. Defaults to JIRA_USERNAME from env if not provided.
      status_filter: Optional status to filter by (e.g. "In Progress"). If omitted, returns all open stories.
  """
  username = username or os.getenv("JIRA_USERNAME")
  if not username:
    raise ValueError("No username provided and JIRA_USERNAME is not set in environment.")
  jira = _get_jira_client()
  project_key = _resolve_project_key(jira)
  base_url = jira.server_url

  jql = (
    f'project = "{project_key}" AND assignee = "{username}" '
    f"AND status != Done"
  )
  if status_filter:
    jql = (
      f'project = "{project_key}" AND assignee = "{username}" '
      f'AND status = "{status_filter}"'
    )
  jql += " ORDER BY priority ASC, updated DESC"

  issues = jira.search_issues(jql, maxResults=50)

  stories = sorted(
    [_build_story(issue, base_url) for issue in issues],
    key=lambda s: _priority_rank(s["priority"]),
  )
  return json.dumps({"stories": stories, "total": len(stories), "assignee": username})


@mcp.tool()
def get_boards(name_filter: str | None = None) -> str:
  """
  List available JIRA boards, optionally filtered by name.

  Args:
      name_filter: Optional partial name to filter boards by.
  """
  jira = _get_jira_client()

  if name_filter:
    boards = jira.boards(name=name_filter)
  else:
    boards = jira.boards()

  results = [
    {"id": b.id, "name": b.name, "type": getattr(b, "type", None)}
    for b in boards
  ]
  return json.dumps({"boards": results, "total": len(results)})


@mcp.tool()
def get_sprint_details(board_name: str | None = None, state: str = "active") -> str:
  """
  Get sprint details for a board, including sprint ID, name, dates, and state.

  Args:
      board_name: The name of the JIRA board. Uses JIRA_DEFAULT_BOARD if omitted.
      state: Sprint state filter: "active", "closed", or "future" (default: "active").
  """
  jira = _get_jira_client()

  board = _resolve_board(jira, board_name)
  sprints = jira.sprints(board["id"], state=state)

  results = []
  for s in sprints:
    results.append({
      "id": s.id,
      "name": s.name,
      "state": s.state,
      "start_date": getattr(s, "startDate", None),
      "end_date": getattr(s, "endDate", None),
      "board": board["name"],
    })

  return json.dumps({"sprints": results, "total": len(results)})


@mcp.tool()
def get_available_transitions(story_id: str) -> str:
  """
  Get the available workflow transitions for a JIRA issue.

  Useful for discovering what statuses you can move an issue to.

  Args:
      story_id: The JIRA issue key (e.g. PROJ-456).
  """
  jira = _get_jira_client()
  transitions = jira.transitions(story_id)
  results = [{"id": t["id"], "name": t["name"]} for t in transitions]
  return json.dumps({"story_id": story_id, "transitions": results})


@mcp.tool()
def bulk_assign(story_ids: list[str], assignee: str | None = None) -> str:
  """
  Assign multiple JIRA issues to the same user.

  Args:
      story_ids: List of JIRA issue keys (e.g. ["PROJ-100", "PROJ-101", "PROJ-102"]).
      assignee: JIRA username to assign all stories to. Defaults to JIRA_USERNAME from env.
  """
  assignee = assignee or os.getenv("JIRA_USERNAME")
  if not assignee:
    raise ValueError("No assignee provided and JIRA_USERNAME is not set in environment.")
  jira = _get_jira_client()
  base_url = jira.server_url
  results = []

  for story_id in story_ids:
    try:
      jira.issue(story_id).update(assignee={"name": assignee})
      results.append({"key": story_id, "status": "assigned"})
    except Exception as e:
      results.append({"key": story_id, "status": "failed", "error": str(e)})

  return json.dumps({
    "assignee": assignee,
    "results": results,
    "succeeded": sum(1 for r in results if r["status"] == "assigned"),
    "failed": sum(1 for r in results if r["status"] == "failed"),
  })


@mcp.tool()
def bulk_transition(story_ids: list[str], status_name: str) -> str:
  """
  Move multiple JIRA issues to the same status.

  Args:
      story_ids: List of JIRA issue keys (e.g. ["PROJ-100", "PROJ-101"]).
      status_name: Target status name (e.g. "Development in progress").
  """
  jira = _get_jira_client()
  results = []

  for story_id in story_ids:
    try:
      transitions = jira.transitions(story_id)
      match = next(
        (t for t in transitions if t["name"].lower() == status_name.lower()),
        None,
      )
      if match is None:
        available = ", ".join(t["name"] for t in transitions)
        results.append({
          "key": story_id,
          "status": "failed",
          "error": f"No transition '{status_name}'. Available: {available}",
        })
      else:
        jira.transition_issue(story_id, match["id"])
        results.append({"key": story_id, "status": "transitioned"})
    except Exception as e:
      results.append({"key": story_id, "status": "failed", "error": str(e)})

  return json.dumps({
    "target_status": status_name,
    "results": results,
    "succeeded": sum(1 for r in results if r["status"] == "transitioned"),
    "failed": sum(1 for r in results if r["status"] == "failed"),
  })


if __name__ == "__main__":
  mcp.run()
