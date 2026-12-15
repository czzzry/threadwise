"""Small, deliberately restricted IMAP adapter for approved Proton job filing."""
import hashlib
import re
from dataclasses import dataclass
from email import policy
from email.parser import BytesParser

from src.live_protonmail_client import _mailbox_name_from_list_entry

MAX_BYTES = 256 * 1024
FOLDERS = ("Folders/Job Stuff", "Folders/Work")
MESSAGE_ID = re.compile(r"<[A-Za-z0-9._%+=/-]+@[A-Za-z0-9.-]+>")


class CleanupError(Exception):
    """Only public instructions, never provider diagnostics or mail content."""


def require(condition, message="Inbox changed or Bridge could not verify the request. Refresh the preview."):
    if not condition:
        raise CleanupError(message)


def checked(result):
    status, data = result
    require(status == "OK", "Bridge refused the operation. Check the folders and refresh.")
    return data


@dataclass
class Mail:
    uid: str
    message: object
    flags: set
    digest: str

    @property
    def mid(self):
        return str(self.message.get("Message-ID", "")).strip()

    @property
    def seen(self):
        return r"\seen" in self.flags

    @property
    def safe(self):
        return (bool(self.digest and MESSAGE_ID.fullmatch(self.mid))
                and not (self.flags - {r"\seen", r"\recent"}))

    @property
    def own_ref(self):
        # Bridge may append the message's own ID even on a standalone delivery.
        ids = self.message.get_all("X-Pm-Internal-Id", [])
        refs = self.message.get_all("References", [])
        if len(ids) != 1 or len(refs) != 1:
            return None
        ref = str(refs[0]).strip()
        expected = f"<{str(ids[0]).strip()}@protonmail.internalid>"
        return ref if ref == expected and MESSAGE_ID.fullmatch(ref) else None

    def identity(self):
        return {"mid": self.mid, "digest": self.digest, "seen": self.seen}


class CleanupBridge:
    def __init__(self, connection):
        self.c = connection
        caps = b" ".join(checked(connection.capability())).upper().split()
        require(b"MOVE" in caps, "Bridge must support IMAP MOVE. No fallback is used.")
        names = {_mailbox_name_from_list_entry(entry) for entry in checked(connection.list())
                 if isinstance(entry, bytes) and b"\\noselect" not in entry.lower()}
        self.folders = [name for name in FOLDERS if name in names]
        require(self.folders, "Create a Proton folder named Job Stuff or Work. Labels cannot file mail.")

    def select(self, box, write=False):
        require(box == "INBOX" or box in self.folders)
        checked(self.c.select(f'"{box}"', readonly=not write))
        version = self.c.response("UIDVALIDITY")[1][0]
        require(version and version.isdigit())
        return version.decode()

    def search(self, *criteria):
        result = checked(self.c.uid("SEARCH", None, *criteria))
        require(result and isinstance(result[0], bytes))
        ids = result[0].decode("ascii").split()
        require(all(uid.isdigit() for uid in ids))
        return ids

    def snapshot(self):
        version = self.select("INBOX")
        uids = self.search("ALL")
        return version, uids

    def fetch(self, uid):
        data = checked(self.c.uid("FETCH", uid, f"(UID FLAGS BODY.PEEK[]<0.{MAX_BYTES + 1}>)"))
        parts = [item for item in data if isinstance(item, tuple)]
        require(len(parts) == 1)
        prefix, raw = parts[0]
        # Bridge can emit UID and FLAGS after the literal.
        meta = b" ".join([prefix] + [x for x in data if isinstance(x, bytes)])
        require(re.search(rb"\bUID " + uid.encode() + rb"\b", meta))
        match = re.search(rb"\bFLAGS \(([^)]*)\)", meta, re.I)
        require(match and isinstance(raw, bytes))
        flags = set(match[1].decode("ascii").lower().split())
        oversized = len(raw) > MAX_BYTES
        msg = BytesParser(policy=policy.default).parsebytes(raw, headersonly=oversized)
        digest = "" if oversized else hashlib.sha256(raw).hexdigest()
        return Mail(uid, msg, flags, digest)

    def locate(self, mid):
        require(MESSAGE_ID.fullmatch(mid))
        return self.search("HEADER", "Message-ID", f'"{mid}"')

    def standalone(self, mid, uid, own_ref=None):
        if self.locate(mid) != [uid]:
            return False
        for header in ("References", "In-Reply-To"):
            if self.search("HEADER", header, f'"{mid}"'):
                return False
            if own_ref:
                require(MESSAGE_ID.fullmatch(own_ref))
                matches = self.search("HEADER", header, f'"{own_ref}"')
                if matches != ([uid] if header == "References" else []):
                    return False
        return True

    def verify(self, uid, item, seen=None):
        live = self.fetch(uid)
        require(live.safe and live.mid == item["mid"] and live.digest == item["digest"])
        require(seen is None or live.seen == seen)
        return live

    def move(self, uid, source, dest, item, version, *, undo=False):
        """One UID, never a sequence number or a whole conversation."""
        require(self.select(source, write=True) == version)
        expected = item["seen"]
        if undo:
            expected = True if item["verified"] else None
        live = self.verify(uid, item, expected)
        require(self.standalone(item["mid"], uid, live.own_ref))
        checked(self.c.uid("MOVE", uid, f'"{dest}"'))
        require(not self.locate(item["mid"]))
        self.select(dest, write=True)
        ids = self.locate(item["mid"])
        require(len(ids) == 1)
        self.set_read(ids[0], item, item["seen"] if undo else True)

    def set_read(self, uid, item, seen):
        if self.verify(uid, item).seen != seen:
            command = "+FLAGS.SILENT" if seen else "-FLAGS.SILENT"
            checked(self.c.uid("STORE", uid, command, r"(\Seen)"))
        self.verify(uid, item, seen)
