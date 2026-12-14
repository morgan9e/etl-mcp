import inspect
import json
import re
import time
from datetime import date, timedelta
from typing import Annotated, Any, Literal
from urllib.parse import parse_qsl, quote, unquote, urlsplit

from pydantic import Field

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp_types import CallToolResult, ImageContent, TextContent

from .canvas import ORIGIN, CanvasClient, CanvasError, origin_of
from .config import PUBLIC_URL
from .content import IMAGE_TYPES, MAX_BYTES, MAX_IMAGE, b64, extract, filename, html_to_markdown, open_url, read_all
from .files import get_link, make_link

Id = Annotated[str | int, Field(description="Canvas ID")]
Limit = Annotated[int | None, Field(ge=1, le=500, description="Maximum number of items to return (default 50).")]
IncludeImages = Annotated[bool, Field(description="Also return the images embedded in the content (up to 5), so you can see them. Default false.")]
Pages = Annotated[str | None, Field(description='PDF pages or slides to read, e.g. "1-10" (default: all; scanned PDFs show 5 pages at a time).')]
AsImages = Annotated[bool, Field(description="Render PDF pages as images (for diagrams, equations, handwriting). Scanned PDFs are always rendered.")]
Offset = Annotated[int | None, Field(ge=0, description="Character offset, to continue reading long text.")]
MaxChars = Annotated[int | None, Field(ge=1000, le=100000, description="Maximum characters to return (default 40000).")]
Desc = lambda text: Field(description=text)  # noqa: E731

TOOLS: list[tuple[Any, str, str, bool]] = []
FILE_PATH = r"/(?:(?:courses|users|groups)/\d+/)?files/(\d+)"


def ident(value: str | int) -> str:
    if not re.fullmatch(r"[\w.:~-]+", str(value)):
        raise CanvasError("Invalid Canvas ID")
    return str(value)


def md(source: Any, limit: int = 20000) -> str | None:
    if not isinstance(source, str) or not source.strip():
        return None
    text = html_to_markdown(source)
    return f"{text[:limit]}\n\n…[truncated, {len(text) - limit} more characters]" if len(text) > limit else text


def pick(obj: dict[str, Any] | None, keys: str) -> dict[str, Any]:
    return {k: obj[k] for k in keys.split() if obj and obj.get(k) is not None}


def compact(d: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in d.items() if v is not None}


def course_codes(ids: list[Any] | None) -> list[str] | None:
    return [f"course_{ident(x)}" for x in ids] if ids else None


async def active_course_codes(c: CanvasClient) -> list[str]:
    return [f"course_{x['id']}" for x in await c.list("/courses", {"enrollment_state": "active"}, 200) if not x.get("access_restricted_by_date")]


def shape_course(c: dict[str, Any]) -> dict[str, Any]:
    enrollments = c.get("enrollments") or []
    graded = next((e for e in enrollments if e.get("computed_current_score") is not None or e.get("computed_current_grade") is not None), None)
    return compact({
        **pick(c, "id name course_code workflow_state start_at end_at time_zone default_view"),
        "term": pick(c["term"], "id name start_at end_at") if c.get("term") else None,
        "grade": pick(graded, "computed_current_score computed_current_grade computed_final_score computed_final_grade") if graded else None,
        "roles": list(dict.fromkeys(e.get("type") for e in enrollments)) if "enrollments" in c else None,
        "teachers": [t.get("display_name") for t in c["teachers"]] if c.get("teachers") is not None else None,
    })


def shape_submission(s: dict[str, Any] | None) -> dict[str, Any] | None:
    if not s:
        return None
    return compact({
        **pick(s, "workflow_state submitted_at graded_at score grade attempt late missing excused late_policy_status submission_type preview_url rubric_assessment"),
        "comments": [pick(x, "author_name created_at comment") for x in s["submission_comments"]] if s.get("submission_comments") else None,
        "attached_files": [pick(f, "id display_name content-type size") for f in s["attachments"]] if s.get("attachments") else None,
        "body": md(s.get("body")),
        "submitted_url": s.get("url"),
    })


def shape_assignment(a: dict[str, Any], full: bool = False) -> dict[str, Any]:
    out = pick(a, "id name due_at unlock_at lock_at points_possible grading_type submission_types published locked_for_user html_url")
    if a.get("locked_for_user") and a.get("lock_explanation"):
        out["lock_explanation"] = a["lock_explanation"]
    if a.get("submission"):
        out["submission"] = shape_submission(a["submission"])
    if full:
        out.update(compact({
            "description": md(a.get("description")),
            "rubric": [compact({**pick(r, "description long_description points"), "ratings": [f"{x.get('points')}: {x.get('description')}" for x in r.get("ratings") or []]})
                       for r in a["rubric"]] if a.get("rubric") else None,
            "allowed_extensions": a.get("allowed_extensions") or None,
            "allowed_attempts": a.get("allowed_attempts"),
        }))
    return out


def shape_module_item(i: dict[str, Any]) -> dict[str, Any]:
    out = pick(i, "id position title type indent content_id page_url external_url html_url completion_requirement")
    if i.get("content_details"):
        out["content_details"] = pick(i["content_details"], "due_at points_possible locked_for_user lock_explanation unlock_at lock_at")
    return out


def shape_topic(t: dict[str, Any], with_message: bool = False) -> dict[str, Any]:
    return compact({
        **pick(t, "id title posted_at last_reply_at user_name discussion_subentry_count unread_count locked pinned assignment_id published html_url context_code"),
        "author": (t.get("author") or {}).get("display_name"),
        "message": md(t.get("message")) if with_message else None,
        "attachments": [pick(f, "id display_name url content-type size") for f in t["attachments"]] if t.get("attachments") else None,
    })


def shape_file(f: dict[str, Any]) -> dict[str, Any]:
    return pick(f, "id display_name filename content-type size folder_id created_at updated_at locked_for_user")


def shape_event(e: dict[str, Any]) -> dict[str, Any]:
    return compact({
        **pick(e, "id title type start_at end_at all_day context_code context_name location_name html_url"),
        "assignment": shape_assignment(e["assignment"]) if e.get("assignment") else None,
        "description": md(e.get("description"), 2000),
    })


def render(header: str, text: str, images: list[tuple[str, str, str]], offset: int | None = None, max_chars: int | None = None) -> Any:
    if images:
        content: list[Any] = [TextContent(text=f"{header}\n{text}".strip())]
        for label, mime, data in images:
            content += [TextContent(text=label)] if label else []
            content.append(ImageContent(data=data, mime_type=mime))
        return CallToolResult(content=content)
    start = min(offset or 0, len(text))
    end = start + (max_chars or 40000)
    more = f"\n\n[Showing characters {start}-{end} of {len(text)}. Call again with offset={end} to continue.]" if end < len(text) else ""
    return f"{header}\n\n{text[start:end]}{more}"


async def attach_files(c: CanvasClient, result: CallToolResult, include_images: bool) -> CallToolResult:
    text = "\n".join(p.text for p in result.content if isinstance(p, TextContent))
    o = re.escape(ORIGIN)
    images = dict.fromkeys(re.findall(rf"!\[[^\]]*\]\((?:{o})?{FILE_PATH}", text))
    found = dict.fromkeys(re.findall(o + FILE_PATH, text) + re.findall(rf"\]\((?:{o})?{FILE_PATH}", text))
    if not found:
        return result
    listing = ", ".join(i + (" (image)" if i in images else "") for i in found)
    content = [*result.content, TextContent(text=f"Canvas files referenced above (file IDs): {listing}. Read them with read_file (images are shown to you); get a download link for the user with get_file.")]
    for file_id in list(images)[:5] if include_images else []:
        try:
            f = await c.get(f"/files/{file_id}")
            if f.get("content-type") not in IMAGE_TYPES or (f.get("size") or 0) > MAX_IMAGE:
                continue
            async with open_url(f["url"], c.auth_headers) as (res, _):
                data = await read_all(res, MAX_IMAGE) if res.is_success else None
            if data:
                content += [TextContent(text=f"Image file {file_id}: {f.get('display_name')}"), ImageContent(data=b64(data), mime_type=f["content-type"])]
        except Exception:
            pass
    return CallToolResult(content=content, is_error=result.is_error)


def tool(description: str, open_world: bool = False):
    def register(fn):
        params = list(inspect.signature(fn).parameters.values())[1:]

        async def wrapper(**kwargs: Any) -> CallToolResult:
            started = time.monotonic()
            try:
                token = get_access_token()
                if not token:
                    raise CanvasError("Sign-in required")
                c = CanvasClient(token.canvas["token"], token.canvas.get("kind") == "session")
                result = await fn(c, **kwargs)
                if not isinstance(result, CallToolResult):
                    text = result if isinstance(result, str) else json.dumps(result, indent=2, ensure_ascii=False)
                    result = CallToolResult(content=[TextContent(text=text)])
                if fn.__name__ != "read_file":
                    result = await attach_files(c, result, kwargs.get("include_images", False))
            except CanvasError as err:
                result = CallToolResult(content=[TextContent(text=str(err))], is_error=True)
            except Exception as err:
                result = CallToolResult(content=[TextContent(text=f"Unexpected error: {err}")], is_error=True)
            args = json.dumps({k: v for k, v in kwargs.items() if v not in (None, False)}, ensure_ascii=False, default=str)[:200]
            status = f"ERROR {result.content[0].text[:300]}" if result.is_error else "ok"
            print(f"[tool] {fn.__name__} {args} {int((time.monotonic() - started) * 1000)}ms {status}", flush=True)
            return result

        wrapper.__name__ = fn.__name__
        wrapper.__signature__ = inspect.Signature(params, return_annotation=CallToolResult)
        wrapper.__annotations__ = {p.name: p.annotation for p in params} | {"return": CallToolResult}
        TOOLS.append((wrapper, fn.__name__, description, open_world))
        return fn

    return register


@tool("Get the profile of the Canvas user who owns the access token (name, email, time zone).")
async def get_profile(c: CanvasClient):
    return pick(await c.get("/users/self/profile"), "id name short_name sortable_name primary_email login_id time_zone locale")


@tool("List the user's Canvas courses, with term, roles and current grade.")
async def list_courses(c: CanvasClient, enrollment_state: Annotated[Literal["active", "completed", "invited_or_pending", "all"] | None, Desc("Default: active.")] = None, limit: Limit = None):
    state = enrollment_state or "active"
    items = await c.list("/courses", {"enrollment_state": None if state == "all" else state, "include": ["term", "total_scores", "teachers"]}, limit or 50)
    return [shape_course(x) for x in items if not x.get("access_restricted_by_date")]


@tool("Get one course, including its syllabus converted to Markdown.")
async def get_course(c: CanvasClient, course_id: Id, include_syllabus: Annotated[bool, Desc("Default: true.")] = True, include_images: IncludeImages = False):
    course = await c.get(f"/courses/{ident(course_id)}", {"include": ["term", "total_scores", "teachers"] + (["syllabus_body"] if include_syllabus else [])})
    return compact({**shape_course(course), "syllabus": md(course.get("syllabus_body"))})


@tool("List assignments in a course with due dates and the user's submission status.")
async def list_assignments(
    c: CanvasClient,
    course_id: Id,
    bucket: Annotated[Literal["past", "overdue", "undated", "ungraded", "unsubmitted", "upcoming", "future"] | None, Desc("Filter assignments by state relative to the user.")] = None,
    search_term: str | None = None,
    order_by: Annotated[Literal["position", "name", "due_at"] | None, Desc("Default: due_at.")] = None,
    limit: Limit = None,
):
    params = {"include": ["submission"], "bucket": bucket, "search_term": search_term, "order_by": order_by or "due_at"}
    return [shape_assignment(x) for x in await c.list(f"/courses/{ident(course_id)}/assignments", params, limit or 50)]


@tool("Get an assignment's full instructions (Markdown), rubric, and the user's submission.")
async def get_assignment(c: CanvasClient, course_id: Id, assignment_id: Id, include_images: IncludeImages = False):
    return shape_assignment(await c.get(f"/courses/{ident(course_id)}/assignments/{ident(assignment_id)}", {"include": ["submission"]}), True)


@tool("Get the user's own submission for an assignment, with grade, comments, rubric assessment and submitted files.")
async def get_submission(c: CanvasClient, course_id: Id, assignment_id: Id):
    path = f"/courses/{ident(course_id)}/assignments/{ident(assignment_id)}/submissions/self"
    return shape_submission(await c.get(path, {"include": ["submission_comments", "rubric_assessment"]}))


@tool("List a course's modules (the weekly/lecture structure) and, by default, the items in each.")
async def list_modules(c: CanvasClient, course_id: Id, include_items: Annotated[bool, Desc("Default: true.")] = True, search_term: str | None = None, limit: Limit = None):
    cid = ident(course_id)
    modules = []
    for m in await c.list(f"/courses/{cid}/modules", {"include": ["items", "content_details"] if include_items else None, "search_term": search_term}, limit or 50):
        out = pick(m, "id name position unlock_at state completed_at items_count published")
        if include_items:
            items = m["items"] if m.get("items") is not None else await c.list(f"/courses/{cid}/modules/{m['id']}/items", {"include": ["content_details"]}, 200)
            out["items"] = [shape_module_item(i) for i in items]
        modules.append(out)
    return modules


@tool("List the items (pages, files, assignments, links…) in one module.")
async def list_module_items(c: CanvasClient, course_id: Id, module_id: Id, limit: Limit = None):
    items = await c.list(f"/courses/{ident(course_id)}/modules/{ident(module_id)}/items", {"include": ["content_details"]}, limit or 100)
    return [shape_module_item(i) for i in items]


@tool("List wiki pages (often lecture notes) in a course.")
async def list_pages(c: CanvasClient, course_id: Id, search_term: str | None = None, limit: Limit = None):
    items = await c.list(f"/courses/{ident(course_id)}/pages", {"search_term": search_term, "sort": "title"}, limit or 50)
    return [pick(p, "page_id url title updated_at front_page published locked_for_user html_url") for p in items]


@tool('Read a course page\'s content as Markdown. Use the page `url` slug (from list_pages or module items\' page_url), a numeric page_id, or "front_page".')
async def get_page(c: CanvasClient, course_id: Id, page: Annotated[str, Field(min_length=1, description='Page url slug, page_id, or "front_page".')], include_images: IncludeImages = False):
    slug = "front_page" if page == "front_page" else f"pages/{f'page_id:{page}' if page.isdigit() else quote(page, safe='')}"
    p = await c.get(f"/courses/{ident(course_id)}/{slug}")
    return compact({**pick(p, "page_id url title updated_at html_url locked_for_user lock_explanation"), "body": md(p.get("body"))})


@tool("List course announcements. Defaults to all active courses over the last 14 days.")
async def list_announcements(
    c: CanvasClient,
    course_ids: Annotated[list[Id] | None, Desc("Courses to include; default: all active courses.")] = None,
    start_date: Annotated[str | None, Desc("yyyy-mm-dd or ISO 8601; default 14 days ago.")] = None,
    end_date: Annotated[str | None, Desc("yyyy-mm-dd or ISO 8601.")] = None,
    include_message: Annotated[bool, Desc("Include the announcement text (default true).")] = True,
    limit: Limit = None,
    include_images: IncludeImages = False,
):
    codes = course_codes(course_ids) or await active_course_codes(c)
    items = await c.list("/announcements", {"context_codes": codes, "start_date": start_date, "end_date": end_date}, limit or 30) if codes else []
    return [shape_topic(t, include_message) for t in items]


@tool("List discussion topics in a course.")
async def list_discussions(c: CanvasClient, course_id: Id, search_term: str | None = None, limit: Limit = None):
    items = await c.list(f"/courses/{ident(course_id)}/discussion_topics", {"search_term": search_term, "order_by": "recent_activity"}, limit or 50)
    return [shape_topic(t) for t in items]


@tool("Read a discussion topic (or announcement) and, by default, its replies.")
async def get_discussion(c: CanvasClient, course_id: Id, topic_id: Id, include_replies: Annotated[bool, Desc("Default: true.")] = True, include_images: IncludeImages = False):
    base = f"/courses/{ident(course_id)}/discussion_topics/{ident(topic_id)}"
    topic = shape_topic(await c.get(base), True)
    if not include_replies:
        return topic
    try:
        view = await c.get(f"{base}/view")
    except CanvasError as err:
        return {**topic, "replies_note": "Replies hidden" if err.status == 403 else "Replies unavailable"}
    names = {p.get("id"): p.get("display_name") for p in view.get("participants") or []}

    def shape(e: dict[str, Any]) -> dict[str, Any]:
        return compact({
            "author": names.get(e.get("user_id"), e.get("user_id")),
            "created_at": e.get("created_at"),
            "message": "[deleted]" if e.get("deleted") else md(e.get("message"), 4000),
            "replies": [shape(r) for r in e["replies"]] if e.get("replies") else None,
        })

    return {**topic, "replies": [shape(e) for e in view.get("view") or []]}


@tool("List files in a course (lecture slides, readings…), or the user's personal files if no course_id is given. Use read_file to read one, or get_file for a download link.")
async def list_files(c: CanvasClient, course_id: Id | None = None, search_term: Annotated[str | None, Desc("At least 2 characters.")] = None, limit: Limit = None):
    path = f"/courses/{ident(course_id)}/files" if course_id is not None else "/users/self/files"
    try:
        return [shape_file(f) for f in await c.list(path, {"search_term": search_term, "sort": "updated_at", "order": "desc"}, limit or 50)]
    except CanvasError as err:
        if course_id is None or err.status not in (401, 403):
            raise
    term = (search_term or "").lower()
    files = [
        {"id": i.get("content_id"), "display_name": i.get("title"), "module": m.get("name")}
        for m in await c.list(f"/courses/{ident(course_id)}/modules", {"include": ["items"]}, 200)
        for i in m.get("items") or []
        if i.get("type") == "File" and term in (i.get("title") or "").lower()
    ]
    return {"note": "This course hides its Files section; these are the files linked from its modules (id = file ID for read_file / get_file).", "files": files[: limit or 50]}


@tool("Get a file's metadata and a temporary download link the user can open.")
async def get_file(c: CanvasClient, file_id: Id):
    f = await c.get(f"/files/{ident(file_id)}")
    link, expires = make_link(c, str(f["id"]), f.get("display_name") or "")
    return {**shape_file(f), "download_link": link, "download_link_expires": expires}


@tool("Download a course file on the server and return its contents: text of PDFs (page by page; scanned PDFs as page images), PowerPoint (slides and speaker notes), Word, Excel, HWPX, HTML and text/code files; images are returned as images. Also gives a temporary download link for the user. Old binary .hwp/.ppt/.doc files can't be read.")
async def read_file(
    c: CanvasClient,
    file: Annotated[str | int, Field(description="File ID (from list_files, or a File module item's content_id) or a Canvas file URL.")],
    pages: Pages = None,
    as_images: AsImages = False,
    offset: Offset = None,
    max_chars: MaxChars = None,
):
    s = str(file)
    m = re.fullmatch(r"(\d+)", s) or (re.search(r"/files/(\d+)", s) if origin_of(s) in (ORIGIN, "://") else None)
    if not m:
        raise CanvasError("Invalid file ID")
    f = await c.get(f"/files/{m[1]}")
    name, ctype, size = f.get("display_name") or "", f.get("content-type") or "", f.get("size") or 0
    link, _ = make_link(c, str(f["id"]), name)
    header = f"File: {name} ({ctype or 'unknown type'}, {size // 1024} KB)\nDownload link (valid 1 hour): {link}"
    if f.get("locked_for_user") or not f.get("url"):
        return f"{header}\n\n{md(f.get('lock_explanation')) or 'File locked'}"
    if size > MAX_BYTES:
        return f"{header}\n\nFile too large"
    async with open_url(f["url"], c.auth_headers) as (res, _):
        if not res.is_success:
            raise CanvasError("Download failed", res.status_code)
        buf = await read_all(res)
    return render(header, *await extract(buf, ctype or res.headers.get("content-type", ""), name, pages, as_images), offset, max_chars)


@tool("Open a link and return its content as text. Canvas links (pages, assignments, discussions, announcements, files, module items, /api/v1 URLs) are read with the user's Canvas login; other web pages and files are fetched publicly without credentials. Use this for links inside pages, announcements and assignment descriptions, and for ExternalUrl module items.", open_world=True)
async def fetch_url(c: CanvasClient, url: str, pages: Pages = None, as_images: AsImages = False, offset: Offset = None, max_chars: MaxChars = None, include_images: IncludeImages = False):
    u = urlsplit(url)
    if u.scheme not in ("http", "https"):
        raise CanvasError("URL not allowed")
    base = urlsplit(PUBLIC_URL).path
    if origin_of(url) == origin_of(PUBLIC_URL) and u.path.startswith(f"{base}/"):
        e = get_link(m[1]) if (m := re.match(rf"{re.escape(base)}/f/([\w-]+)", u.path)) else None
        if not e:
            raise CanvasError("Link expired")
        return await read_file(c, e["file_id"], pages, as_images, offset, max_chars)

    if origin_of(url) == ORIGIN:
        p = unquote(u.path)
        if m := re.match(r"/courses/([^/]+)/pages/([^/]+)", p):
            return await get_page(c, m[1], m[2])
        if m := re.match(r"/courses/([^/]+)/assignments/(\d+)", p):
            return await get_assignment(c, m[1], m[2])
        if m := re.match(r"/courses/([^/]+)/(?:discussion_topics|announcements)/(\d+)", p):
            return await get_discussion(c, m[1], m[2])
        if m := re.search(r"/files/(\d+)", p):
            return await read_file(c, m[1], pages, as_images, offset, max_chars)
        if m := re.match(r"/courses/([^/]+)/modules/items/(\d+)", p):
            seq = await c.get(f"/courses/{ident(m[1])}/module_item_sequence", {"asset_type": "ModuleItem", "asset_id": m[2]})
            item = ((seq.get("items") or [{}])[0] or {}).get("current")
            if not item:
                raise CanvasError("Module item not found")
            kind, content_id = item.get("type"), str(item.get("content_id"))
            if kind == "Page":
                return await get_page(c, m[1], item["page_url"])
            if kind == "Assignment":
                return await get_assignment(c, m[1], content_id)
            if kind == "Discussion":
                return await get_discussion(c, m[1], content_id)
            if kind == "File":
                return await read_file(c, content_id, pages, as_images, offset, max_chars)
            if kind == "ExternalUrl" and item.get("external_url"):
                return await fetch_url(c, item["external_url"], pages, as_images, offset, max_chars)
            return shape_module_item(item)
        if m := re.match(r"/courses/([^/]+)/?$", p):
            return await get_course(c, m[1])
        if p.startswith("/api/v1/"):
            return await c.get(p[len("/api/v1"):], dict(parse_qsl(u.query)))

    async with open_url(url, c.auth_headers, "text/html,application/xhtml+xml,application/pdf,*/*;q=0.8") as (res, final):
        if origin_of(final) == ORIGIN and urlsplit(final).path.startswith("/login"):
            raise CanvasError("Unsupported page")
        if not res.is_success:
            raise CanvasError(f"HTTP {res.status_code}", res.status_code)
        buf = await read_all(res)
    return render(f"URL: {final}", *await extract(buf, res.headers.get("content-type", ""), filename(res, final), pages, as_images), offset, max_chars)


@tool("Get the user's Canvas to-do list (assignments needing submission, items to grade).")
async def get_todo(c: CanvasClient):
    return [compact({
        **pick(t, "type course_id context_name needs_grading_count html_url"),
        "assignment": shape_assignment(t["assignment"]) if t.get("assignment") else None,
        "quiz": pick(t["quiz"], "id title due_at html_url") if t.get("quiz") else None,
    }) for t in await c.list("/users/self/todo", {}, 100)]


@tool("Get the user's upcoming calendar events and assignment due dates.")
async def get_upcoming_events(c: CanvasClient):
    return [shape_event(e) for e in await c.list("/users/self/upcoming_events", {}, 100)]


@tool("List planner items (assignments, quizzes, discussions, pages, notes) across courses for a date range — the student's agenda.")
async def list_planner_items(
    c: CanvasClient,
    start_date: Annotated[str | None, Desc("yyyy-mm-dd or ISO 8601; default today.")] = None,
    end_date: Annotated[str | None, Desc("yyyy-mm-dd or ISO 8601.")] = None,
    course_ids: list[Id] | None = None,
    filter: Literal["new_activity", "incomplete_items", "complete_items"] | None = None,
    limit: Limit = None,
):
    params = {"start_date": start_date or date.today().isoformat(), "end_date": end_date, "context_codes": course_codes(course_ids), "filter": filter}
    out = []
    for p in await c.list("/planner/items", params, limit or 100):
        pl = p.get("plannable") or {}
        out.append(compact({
            "type": p.get("plannable_type"),
            "id": p.get("plannable_id"),
            "title": pl.get("title") or pl.get("name"),
            "course_id": p.get("course_id"),
            "context_name": p.get("context_name"),
            "due_at": pl.get("due_at") or p.get("plannable_date"),
            "points_possible": pl.get("points_possible"),
            "submissions": p.get("submissions") or None,
            "marked_complete": (p.get("planner_override") or {}).get("marked_complete"),
            "new_activity": p.get("new_activity") or None,
            "html_url": p.get("html_url"),
        }))
    return out


@tool("List calendar events (or assignment due dates) for courses in a date range.")
async def list_calendar_events(
    c: CanvasClient,
    course_ids: Annotated[list[Id] | None, Field(max_length=10, description="Up to 10 courses; default: all active courses (first 10).")] = None,
    type: Annotated[Literal["event", "assignment"] | None, Desc("Default: event.")] = None,
    start_date: Annotated[str | None, Desc("yyyy-mm-dd or ISO 8601; default today.")] = None,
    end_date: Annotated[str | None, Desc("yyyy-mm-dd or ISO 8601; default 30 days after start.")] = None,
    limit: Limit = None,
):
    start = start_date or date.today().isoformat()
    try:
        end = end_date or (date.fromisoformat(start[:10]) + timedelta(days=30)).isoformat()
    except ValueError:
        raise CanvasError("Invalid start_date")
    codes = course_codes(course_ids) or (await active_course_codes(c))[:10]
    return [shape_event(e) for e in await c.list("/calendar_events", {"context_codes": codes, "type": type or "event", "start_date": start, "end_date": end}, limit or 100)]


@tool("Get the user's current and final grades in every active course (or one course).")
async def get_grades(c: CanvasClient, course_id: Id | None = None):
    enrollments = await c.list("/users/self/enrollments", {"type": ["StudentEnrollment"], "state": ["active"]}, 200)
    names = {str(x.get("id")): x.get("name") for x in await c.list("/courses", {"enrollment_state": "active"}, 200)}
    return [
        compact({"course_id": e.get("course_id"), "course_name": names.get(str(e.get("course_id"))), **pick(e.get("grades"), "current_score current_grade final_score final_grade html_url")})
        for e in enrollments if course_id is None or str(e.get("course_id")) == ident(course_id)
    ]
