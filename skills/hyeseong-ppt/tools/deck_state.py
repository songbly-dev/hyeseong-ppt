"""Read and update the inert layout, course and copy descriptors in a single HTML deck."""
import contextlib
import ctypes
import fcntl
import hashlib
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
import unicodedata
import uuid


STATE = re.compile(rb'(<script id="deckOrder" type="application/json">)([^<]*)(</script>)')
COURSE_DEFAULTS = re.compile(rb'<script id="deckCourseDefaults" type="application/json">([^<]*)</script>')
LIMIT = 512 * 1024
COPY_ID = re.compile(r"copy-[a-z0-9-]{8,64}")
GROUP_ID = re.compile(r"group-[a-z0-9-]{8,64}")
COURSE_ID = re.compile(r"course-[a-z0-9-]{8,64}")
INLINE_ASSET = re.compile(r"""data:[^"'<>&\s]+""")


class Conflict(Exception):
    pass


class Sections(HTMLParser):
    def __init__(self, data):
        super().__init__()
        self.ids = []
        self.copy_sources = {}
        self.feed(data.decode("utf-8"))
        self.close()

    def handle_starttag(self, tag, attributes):
        attrs = dict(attributes)
        if tag == "section" and "slide" in (attrs.get("class") or "").split():
            slide_id = attrs.get("data-slide-id") or ""
            self.ids.append(slide_id)
            if slide_id and attrs.get("data-clone-source"):
                self.copy_sources[slide_id] = attrs["data-clone-source"]

    def stable_ids(self):
        reserved = set(self.ids)
        seen = set()
        for index, original in enumerate(self.ids, 1):
            slide_id = original
            if not slide_id or slide_id in seen:
                slide_id = f"slide-{index}"
                while slide_id in reserved:
                    slide_id += "-"
                reserved.add(slide_id)
            seen.add(slide_id)
        return seen


def state_block(data):
    matches = list(STATE.finditer(data))
    if len(matches) != 1:
        raise ValueError("expected exactly one deckOrder block")
    block = matches[0]
    value = json.loads(block[2])
    if not isinstance(value, dict):
        raise ValueError("invalid embedded state")
    return block, value


def revision(st):
    return f"{st.st_dev}:{st.st_ino}:{st.st_size}:{st.st_mtime_ns}:{st.st_ctime_ns}"


def snapshot(path):
    with open(path, "rb") as stream:
        data = stream.read()
        st = os.fstat(stream.fileno())
    return data, st


def lock_directory():
    lock_dir = Path.home() / ".cache" / "hyeseong-ppt-locks"
    lock_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory = lock_dir.lstat()
    if not stat.S_ISDIR(directory.st_mode) or directory.st_uid != os.getuid() or stat.S_IMODE(directory.st_mode) != 0o700:
        raise PermissionError("lock directory must be private")
    return lock_dir


@contextlib.contextmanager
def lock_file(path):
    # Keep this lock stable across atomic replacements and share it with the local editor.
    canonical = unicodedata.normalize("NFC", os.path.realpath(path))
    if sys.platform == "darwin":
        canonical = canonical.casefold()
    key = hashlib.sha256(os.fsencode(canonical)).hexdigest()
    with open(lock_directory() / key, "a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def replace_file(path, data, before):
    fd, temporary = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".deck-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), stat.S_IMODE(before.st_mode))
            if sys.platform == "darwin":
                # COPYFILE_ACL | COPYFILE_XATTR keeps metadata through the atomic rename.
                copy = ctypes.CDLL(None, use_errno=True).fcopyfile
                with open(path, "rb") as original:
                    if revision(os.fstat(original.fileno())) != revision(before):
                        raise Conflict("file changed on disk")
                    if copy(original.fileno(), stream.fileno(), None, 5) != 0:
                        error = ctypes.get_errno()
                        raise OSError(error, os.strerror(error))
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if revision(os.stat(path)) != revision(before):
            raise Conflict("file changed on disk")
        os.replace(temporary, path)
        return os.stat(path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def validate_groups(groups, order, hidden):
    if not isinstance(groups, list):
        raise ValueError("invalid groups")
    positions = {slide_id: index for index, slide_id in enumerate(order)}
    claimed = set()
    invisible = set(hidden)
    group_ids = set()
    for group in groups:
        fields = {"name", "ids", "enabled"}
        if not isinstance(group, dict) or not fields <= group.keys() <= fields | {"id"}:
            raise ValueError("invalid group fields")
        if "id" in group:
            ident = group["id"]
            if not isinstance(ident, str) or not GROUP_ID.fullmatch(ident) or ident in group_ids:
                raise ValueError("invalid group ID")
            group_ids.add(ident)
        name, members, enabled = group["name"], group["ids"], group["enabled"]
        if (not isinstance(name, str) or not name.strip() or len(name) > 60 or
                not isinstance(enabled, bool) or not isinstance(members, list) or
                not members or any(not isinstance(item, str) or item not in positions for item in members) or
                len(set(members)) != len(members) or claimed.intersection(members)):
            raise ValueError("invalid group name, visibility, or membership")
        start = positions[members[0]]
        if order[start:start + len(members)] != members:
            raise ValueError("group members must be consecutive and in deck order")
        claimed.update(members)
        if not enabled:
            invisible.update(members)
    if len(invisible) == len(order):
        raise ValueError("all slides hidden")


def validate_copies(copies, sections, ids):
    if not isinstance(copies, list):
        raise ValueError("invalid copy descriptors")
    seen = set()
    fields = {"id", "source", "text", "diagrams"}
    for copy in copies:
        if not isinstance(copy, dict) or not fields <= copy.keys() <= fields | {"note"}:
            raise ValueError("invalid copy fields")
        ident, source = copy["id"], copy["source"]
        if (not isinstance(ident, str) or not COPY_ID.fullmatch(ident) or ident in seen or
                not isinstance(source, str) or source not in ids or source == ident or
                (ident in ids and sections.copy_sources.get(ident) != source)):
            raise ValueError("invalid copy IDs")
        if "note" in copy and (not isinstance(copy["note"], str) or len(copy["note"]) > 65536):
            raise ValueError("invalid copy note")
        for field in ("text", "diagrams"):
            pairs = copy[field]
            if (not isinstance(pairs, list) or any(
                not isinstance(pair, list) or len(pair) != 2 or type(pair[0]) is not int or pair[0] < 0 or
                not isinstance(pair[1], str) or len(pair[1]) > 65536 or INLINE_ASSET.search(pair[1])
                for pair in pairs
            )):
                raise ValueError("invalid copy changes")
        seen.add(ident)
    return seen


def validate_courses(courses, selected, group_ids):
    if not isinstance(courses, list):
        raise ValueError("invalid courses")
    seen = set()
    for course in courses:
        if not isinstance(course, dict) or course.keys() != {"id", "name", "groups"}:
            raise ValueError("invalid course fields")
        ident, name, groups = course["id"], course["name"], course["groups"]
        if (not isinstance(ident, str) or not COURSE_ID.fullmatch(ident) or ident in seen or
                not isinstance(name, str) or not name.strip() or len(name) > 60 or
                not isinstance(groups, list) or
                any(not isinstance(group, str) or group not in group_ids for group in groups) or
                len(set(groups)) != len(groups)):
            raise ValueError("invalid course name or assignment")
        seen.add(ident)
    if selected is not None and (not isinstance(selected, str) or selected not in seen):
        raise ValueError("invalid selected course")


def patch(path, request):
    required = {"revision", "order", "hidden"}
    optional = {"groups", "copies", "courses", "course", "active", "step"}
    if not isinstance(request, dict) or not required <= request.keys() <= required | optional:
        raise ValueError("invalid request fields")
    base = request["revision"]
    if base is not None and (not isinstance(base, str) or not re.fullmatch(r"[0-9a-f]{32}", base)):
        raise ValueError("invalid revision")
    order, hidden = request["order"], request["hidden"]
    if any(not isinstance(items, list) or not all(isinstance(item, str) for item in items)
           for items in (order, hidden)):
        raise ValueError("invalid slide lists")
    with lock_file(path):
        data, before = snapshot(path)
        block, state = state_block(data)
        if request["revision"] != state.get("revision"):
            raise Conflict("deck layout changed")
        sections = Sections(data)
        ids = sections.stable_ids()
        copies = request.get("copies", state.get("copies", []))
        ids |= validate_copies(copies, sections, ids)
        if (not ids or len(order) != len(ids) or set(order) != ids or
                len(set(hidden)) != len(hidden) or not set(hidden) < ids):
            raise ValueError("invalid slide IDs or all slides hidden")
        groups = request.get("groups", state.get("groups", []))
        validate_groups(groups, order, hidden)
        if "courses" in request or "course" in request or "courses" in state:
            group_ids = {group["id"] for group in groups if "id" in group}
            defaults = COURSE_DEFAULTS.search(data)
            if defaults:
                group_ids.update(group["id"] for group in json.loads(defaults[1]).get("groups", []))
            courses = request.get("courses", state.get("courses", []))
            selected = request.get("course", state.get("course"))
            if "courses" not in request:
                # An older editor may have ungrouped slides without sending assignments.
                courses = [{**course, "groups": [group for group in course["groups"] if group in group_ids]}
                           for course in courses]
            validate_courses(courses, selected, group_ids)
            state.update(courses=courses, course=selected)
        if "active" in request:
            active = request["active"]
            step = request.get("step")
            if ((active is not None and (not isinstance(active, str) or active not in ids)) or
                    (step is not None and (not isinstance(step, str) or len(step) > 60))):
                raise ValueError("invalid active slide")
            state.update(active=active, step=step)
        if "groups" in request:
            state["groups"] = groups
        if "copies" in request:
            state["copies"] = copies
        state.update(order=order, hidden=hidden, revision=uuid.uuid4().hex)
        serialized = json.dumps(state, ensure_ascii=True, separators=(",", ":")).replace("<", "\\u003c")
        result = data[:block.start(2)] + serialized.encode() + data[block.end(2):]
        after = replace_file(path, result, before)
        return {"revision": state["revision"], "previousFileRevision": revision(before),
                "fileRevision": revision(after)}


def mark_html(data, mode, file_revision=None):
    marker = f'<meta name="deck-state-server" content="{mode}">'
    if file_revision:
        marker += f'<meta name="deck-file-revision" content="{file_revision}">'
    return re.sub(rb"<head(?:\s[^>]*)?>", lambda match: match[0] + marker.encode(),
                  data, count=1, flags=re.IGNORECASE)
