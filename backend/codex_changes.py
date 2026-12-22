"""In-memory, per-turn edit previews. Never infer edits from approval items."""
from hashlib import blake2s
import json
import os
from pathlib import Path
import re

from .codex_requests import Display, displayed


MAX_FILES = 300
MAX_FILE = 128 * 1024
MAX_TEXT = 256 * 1024
SECRET = re.compile(
    r".*\.(pem|key|pfx|p12|jks|keystore|kdbx)|id_(rsa|ed25519|ecdsa).*|[._]netrc|"
    r"\.npmrc|\.pypirc|\.git-credentials|credentials(\.json)?|secrets\..*|"
    r".*secret.*\.(json|yaml|yml|toml)|service-account.*\.json", re.S)
ESCAPES = dict(zip('abfnrtv"\\', b'\a\b\f\n\r\t\v"\\'))


def secret(path):
    if not path:
        return False
    path = path.replace("\\", "/").lower()
    if path.startswith(("//", "/?/", "/??/", "/device/", "/global??/")):
        return True
    path = re.sub(r"^[a-z]:/", "", path)
    if ":" in path or re.search(r"~[0-9]+(?:[./ ]|$)", path):
        return True
    *parts, name = (p.rstrip(" .") for p in path.split("/"))
    return (any(p in {".ssh", ".aws", ".gnupg"} for p in parts)
            or name.startswith(".env") and name not in {".env.example", ".env.sample", ".env.template"}
            or bool(SECRET.fullmatch(name)))


def clip(text, limit):
    raw = text.encode()
    return raw[:limit].decode(errors="ignore"), len(raw) > limit


def unquote(value):
    """Git quotes bytes, including individual octets of a UTF-8 character."""
    if not value.startswith('"'):
        return value
    if len(value) < 2 or value[-1] != '"':
        raise ValueError
    data = bytearray()
    i = 1
    while i < len(value) - 1:
        char = value[i]
        i += 1
        if char == '"':
            raise ValueError
        if char != "\\":
            data.extend(char.encode())
        elif value[i] in ESCAPES:
            data.append(ESCAPES[value[i]])
            i += 1
        elif re.fullmatch("[0-3][0-7]{2}", value[i:i+3]):
            data.append(int(value[i:i+3], 8))
            i += 3
        else:
            raise ValueError
    return data.decode()


def names(header):
    # Spaces are not quoted by default. Prefer equal pairs for mode-only changes.
    pos = len(header) // 2
    if header.startswith("a/") and header[pos:pos+3] == " b/" and header[2:pos] == header[pos+3:]:
        return header[2:pos], header[pos+3:]
    if header.startswith('"'):
        end = re.match(r'"(?:[^"\\]|\\.)*" ', header)
        if not end:
            raise ValueError
        first, second = header[:end.end()-1], header[end.end():]
    else:
        first, second = re.split(r' (?="?b/)', header, maxsplit=1)
    first, second = unquote(first), unquote(second)
    if not first.startswith("a/") or not second.startswith("b/"):
        raise ValueError
    return first[2:], second[2:]


def mapped(folder, name):
    if not name or "\0" in name or len(name) > 4096:
        raise ValueError
    name = name.replace("\\", "/")
    path = folder / name
    if name.startswith("//") or path.drive.startswith("\\\\"):
        return name, True
    full = Path(os.path.normpath(path))
    if full.is_relative_to(folder):
        return full.relative_to(folder).as_posix(), False
    return str(full), True


def parse_block(folder, block, budget, rows):
    header, _, body = block.partition("\n")
    if len(header) > 32768:
        raise ValueError
    old, new = names(header.rstrip("\r"))
    source, dest = old, new
    kind = "update"
    hunks = ""
    binary = False
    for match in re.finditer(r"[^\n]*\n|[^\n]+$", body):
        line = match[0].removesuffix("\n")
        line = line.removesuffix("\r")
        if line.startswith("@@ "):
            hunks = body[match.start():]
            break
        if line.startswith(("Binary files ", "GIT binary patch")):
            binary = True
            break
        if line.startswith("new file mode "):
            kind = "add"
        elif line.startswith("deleted file mode "):
            kind = "delete"
        elif line.startswith("rename from "):
            old = unquote(line[12:])
        elif line.startswith("rename to "):
            new = unquote(line[10:])
        elif line.startswith(("--- ", "+++ ")):
            value = unquote(line[4:].rstrip("\t"))
            if value == "/dev/null":
                kind = "add" if line.startswith("---") else "delete"
            elif line.startswith("---"):
                old = value.removeprefix("a/")
            else:
                new = value.removeprefix("b/")
    if kind == "delete":
        new = old
    if new != old and kind == "update":
        kind = "rename"
    path, outside = mapped(folder, new)
    previous, was_outside = mapped(folder, old)
    key = blake2s(path.encode(), digest_size=12).hexdigest()
    added, removed = hunks.count("\n+"), hunks.count("\n-")
    rows.added += added
    rows.removed += removed
    if len(rows.ids) < MAX_IDENTITIES:
        rows.ids.add(key)
    if len(rows) >= MAX_FILES:
        return None
    hidden = any(secret(p) for p in (source, dest, old, new, str(folder / path), str(folder / previous)))
    display = Display()
    text, cut = displayed("" if hidden else hunks, min(MAX_FILE, budget), display)
    return dict(id=key,
                path=display(path), outside_project=outside or was_outside,
                old_path=display(previous) if kind == "rename" else None, change=kind,
                added=added, removed=removed,
                secret=hidden, binary=binary, truncated=cut,
                has_escapes=display.has_escapes, diff=text)


# Independent of the preview rows and of eviction under approval pressure.
MAX_IDENTITIES = 16384


class Rows(list):
    def __init__(self):
        super().__init__()
        self.ids = set()
        self.added = self.removed = 0


def blocks(diff):
    start = 0
    for match in re.finditer(r"(?m)^diff --git ", diff):
        yield diff[start:match.start()]
        start = match.end()
    yield diff[start:]


def parse(folder, diff):
    rows, budget = Rows(), MAX_TEXT
    if not isinstance(diff, str):
        return rows, True
    stream = blocks(diff)
    cut = bool(next(stream).strip())
    for block in stream:
        try:
            row = parse_block(folder, block, budget, rows)
        except (ValueError, IndexError, OSError, OverflowError):
            cut = True
            continue
        if row is None:
            cut = True
            continue
        budget -= len(row["diff"].encode())
        rows.append(row)
    return rows, cut


def cost(value):
    return len(json.dumps(value, ensure_ascii=False).encode())


class Edits:
    def __init__(self):
        self.number = self.commands = self.revision = 0
        self.turns = {}
        self.summary = dict(files=0, added=0, removed=0)
        self.lost = self.previous_lost = False
        self.previous = self.summary
        self.ids = self.previous_ids = set()

    def begin(self):
        self.previous_ids = self.ids
        self.previous_lost = self.lost
        self.number += 1
        self.previous = self.summary

    def detail(self):
        return dict(**self.summary, commands=self.commands, revision=self.revision)

    def command(self):
        self.commands += 1
        self.revision += 1

    def replace(self, parsed, budget):
        rows, cut = parsed
        self.revision += 1
        self.turns.pop(self.number, None)
        self.lost = self.previous_lost
        self.ids = self.previous_ids.copy()
        for key in rows.ids:
            if len(self.ids) >= MAX_IDENTITIES:
                cut = True
                break
            self.ids.add(key)
        self.summary = dict(files=len(self.ids), added=self.previous["added"] + rows.added,
                            removed=self.previous["removed"] + rows.removed)
        if rows or cut:
            self.turns[self.number] = list(rows), cut
        self.fit(budget)

    def fit(self, budget):
        # Approvals have priority. Drop hunk text first and keep independent counters
        # even if the remaining allowance cannot hold the file metadata.
        if not self.turns:
            return
        used = cost(self.turns)
        if used <= budget:
            return
        self.revision += 1
        for files, _ in reversed(self.turns.values()):
            for row in reversed(files):
                if row["diff"]:
                    used -= cost(row["diff"]) - 2
                    row.update(diff="", truncated=True)
                    if used <= budget:
                        return
        self.lost = True
        while self.turns and used > budget:
            number, turn = self.turns.popitem()
            if number != self.number:
                self.previous_lost = True
            used -= cost({number: turn}) - 2

    def view(self):
        result = {}
        sizes = {}
        truncated = self.lost
        budget = MAX_TEXT
        for number, (files, incomplete) in self.turns.items():
            truncated |= incomplete
            for file in files:
                key = file["id"]
                if key not in result:
                    if len(result) >= MAX_FILES:
                        truncated = True
                        continue
                    result[key] = dict(file, rounds=[], added=0, removed=0)
                    result[key]["truncated"] |= self.lost
                    del result[key]["diff"]
                row = result[key]
                for flag in ("outside_project", "secret", "binary", "has_escapes", "truncated"):
                    row[flag] |= file[flag]
                # Updates preserve a preceding add/rename. Deletion wins
                # until recreation, which replaces the original file.
                if file["change"] == "rename":
                    row.update(old_path=file["old_path"], change="rename")
                elif file["change"] == "delete":
                    row["change"] = "delete"
                elif row["change"] == "delete":
                    row["change"] = "update"
                elif file["change"] == "add":
                    row["change"] = "add"
                for count in ("added", "removed"):
                    row[count] += file[count]
                if row["secret"]:
                    row["rounds"].clear()
                else:
                    remaining = MAX_FILE - sizes.get(key, 0)
                    text, cut = clip(file["diff"], min(remaining, budget))
                    size = len(text.encode())
                    sizes[key] = sizes.get(key, 0) + size
                    budget -= size
                    row["rounds"].append(dict(round=number, diff=text))
                    row["truncated"] |= cut
                truncated |= row["truncated"]
        return dict(scope="task", revision=self.revision, files=list(result.values()),
                    truncated=truncated, commands=self.commands)
