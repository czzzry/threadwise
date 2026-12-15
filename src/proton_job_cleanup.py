"""Manual Proton job review. Daily classification never calls this service."""
import hashlib
import json
import os
import re
import secrets
import tempfile
import threading
import time
from collections import Counter
from email.utils import parseaddr

from src.proton_cleanup_bridge import CleanupBridge, CleanupError, require
from src.rfc822_readable_content import extract_readable_content

LIMIT = 75
TTL = 600
ROLE = re.compile(r"\b(application|applied|applying|job|vacancy|position|candidate|interview|assessment|bewerbung|stelle)\b")
AUTOMATED = re.compile(r"(?:^|[.+_-])(?:no[-_.]?reply|do[-_.]?not[-_.]?reply|notifications?|automated)(?:$|[.+_-])")
ACTION = re.compile(
    r"\?|\b(?:interview\w*|assessments?|test|quiz|exercise|next steps?|feedback|deadline|due by|by "
    r"(?:mon|tue|wed|thu|fri|sat|sun)\w*|within \d+|action required|please|respond|reply to|confirm|"
    r"verify|sign in|log in|additional|missing|incomplete|complete|upload|submit|send us|call|book|"
    r"schedule\w*|availability|invite\w*|invitation|meeting|case study|task|assignment|offer\w*|"
    r"click|consent|questionnaire|request\w*|survey|reference check|challenge|bitte|termin|"
    r"choose|pick|arrange|meet|provide|samples?|speak|chat|connect with|join us|reply|"
    r"response|action|activate|sign|agreement|review and|share|follow up|accept|asap|"
    r"required|reminder|expires?|link below|next round|shortlisted|we need|further information|"
    r"einladung|gespräch|aufgabe|rückmeldung|bestätigen|frist)\b"
)
CLOSURE = re.compile(r"\b(?:position|role|vacancy|job) (?:has (?:now )?been|is|was) (?:closed|filled|cancelled|canceled|on hold|no longer available)\b")
REJECTION = re.compile(
    r"\b(?:not (?:be )?(?:mov(?:e|ing)|proceed(?:ing)|go(?:ing)) (?:forward|ahead)|"
    r"not (?:be )?(?:progressing|pursuing|proceeding with|taking your application further)|"
    r"decided to (?:move forward|proceed|continue) with (?:other|another)|"
    r"application (?:was|has been) (?:unsuccessful|declined|rejected)|"
    r"leider nicht berücksichtigen)\b"
)
RECEIPT = re.compile(
    r"\b(?:we(?: have|'ve)? (?:successfully )?received your application|"
    r"your application (?:was|has been) (?:successfully )?(?:submitted|received)|"
    r"(?:thanks|thank you) for applying (?:for|to)|wir haben (?:ihre|deine) bewerbung erhalten)\b"
)
UNCERTAIN = re.compile(
    r"\b(?:unfortunately|regret|declin\w*|reject\w*|unsuccessful|other candidates|other applicants|"
    r"decided|pursue|chose|chosen|stronger|different direction|closed|filled|not|unable|leider|nicht|won\'t|cannot|other qualified|no longer|narrowed|move ahead with|move forward with)\b"
)


def readable(part):
    text = normalized(extract_readable_content(part))
    # Future contact by the employer is distinct from an instruction for the applicant.
    text = re.sub(r"\b(?:we'll|we will|we may|we can|to) be in touch to discuss the next steps soon\b", "", text)
    text = re.sub(r"\ball the best in your next steps\b", "", text)
    # Ignore only the literal do-not-reply boilerplate, never a request to reply.
    return re.sub(r"\b(?:please )?do not reply to this (?:email|e-mail|message)\b", "", text)


def normalized(value):
    return " ".join(str(value).casefold().replace("’", "'").split())


def topic(msg):
    return re.sub(r"^(?:(?:re|fwd?|aw|wg)\s*:\s*)+", "", normalized(msg.get("Subject", "")))


def classify(mail, record, repeated):
    msg = mail.message
    subject = normalized(msg.get("Subject", ""))
    parts = list(msg.walk())
    texts = [readable(p) for p in parts if p.get_content_type() in
             ("text/plain", "text/html") and not p.is_multipart() and mail.digest]
    text = " ".join([subject] + texts)
    labels = set(record.get("labels", [])) | set(record.get("internal_labels", []))
    if not ROLE.search(text) and not labels.intersection({"EA/Work", "job-related"}):
        return None
    if (repeated or "In-Reply-To" in msg or ("References" in msg and not mail.own_ref)
            or topic(msg) != subject
            or not mail.safe or not subject or not texts or not msg.get("Date")
            or any(len(msg.get_all(field, [])) != 1 for field in ("From", "Subject", "Message-ID"))
            or any(p.defects or p.get_filename() or p.get_content_disposition() == "attachment"
                   or p.get_content_type() not in ("text/plain", "text/html", "multipart/alternative",
                                                   "multipart/mixed", "multipart/related", "image/png", "image/jpeg")
                   for p in parts)):
        return "protected", "Conversation, attachment, flag or uncertain identity"
    if record.get("review_required") or labels - {"EA/Work", "job-related"}:
        return "protected", "Threadwise marked this for attention or another category"
    sender = parseaddr(str(msg.get("From", "")))[1]
    if ("@" not in sender or not (AUTOMATED.search(sender.split("@")[0].lower())
                                  or normalized(msg.get("Auto-Submitted", "")) == "auto-generated")):
        return "protected", "Possibly a personal message"
    if ACTION.search(text):
        return "protected", "Possible action, question, feedback or invitation"
    if CLOSURE.search(text):
        return "closed", "Vacancy closed or filled"
    if REJECTION.search(text):
        return "rejection", "Employer decision"
    if (re.search(r"\b(application|applying|bewerbung)\b", subject)
            and all(RECEIPT.search(t) for t in texts)
            and not UNCERTAIN.search(text) and len(text) <= 3000):
        return "receipt", "Automated confirmation of receipt"
    return "protected", "Unclear job update"


def nonce():
    return secrets.token_urlsafe(24)


class JobCleanup:
    def __init__(self, client_factory, storage, account):
        self.factory = client_factory
        self.storage = storage
        self.account = account
        self.lock = threading.Lock()
        self.plan = None

    def run(self, payload):
        action = payload.get("action")
        require(action in ("preview", "apply", "undo"))
        with self.lock:
            with self.factory().cleanup_connection() as (connection, user):
                bridge = CleanupBridge(connection)
                identity = hashlib.sha256(f"{self.account}\0{user}".encode()).hexdigest()[:24]
                self.journal = self.storage / f"job_cleanup_{identity}.json"
                self.history = json.loads(self.journal.read_text()) if self.journal.exists() else []
                if action == "preview":
                    return self.preview(bridge, identity, user)
                plan, self.plan = self.plan, None
                if action == "undo":
                    return self.undo(bridge, payload)
                require(plan and plan["account"] == identity and plan["token"] == payload.get("token")
                        and time.monotonic() < plan["expires"], "Preview expired. Refresh before filing.")
                return self.apply(bridge, plan, payload)

    def ledger(self):
        path = self.storage / "live_manual_review_ledger.json"
        return json.loads(path.read_text()).get("messages", {}) if path.exists() else {}

    def preview(self, bridge, identity, user):
        self.plan = None
        version, uids = bridge.snapshot()
        ledger = self.ledger()
        mails = [bridge.fetch(uid) for uid in reversed(uids[-LIMIT:])]
        subjects = Counter(topic(m.message) for m in mails)
        ids = Counter(m.mid for m in mails)
        entries, rows = {}, []
        for mail in mails:
            repeated = subjects[topic(mail.message)] > 1 or ids[mail.mid] > 1
            result = classify(mail, ledger.get(mail.uid, {}), repeated)
            if result is None:
                continue
            kind, reason = result
            key = nonce()
            if kind != "protected" and not bridge.standalone(mail.mid, mail.uid, mail.own_ref):
                kind, reason = "protected", "Another Inbox message references this one"
            if kind != "protected":
                entries[key] = dict(mail.identity(), uid=mail.uid, kind=kind)
            rows.append(dict(key=key, kind=kind, reason=reason, seen=mail.seen,
                             sender=str(mail.message["From"] or "")[:200],
                             subject=str(mail.message["Subject"] or "")[:300],
                             date=str(mail.message["Date"] or "")[:80]))
        token, folder = nonce(), bridge.folders[0]
        self.plan = dict(token=token, expires=time.monotonic() + TTL, entries=entries,
                         version=version, uids=uids, account=identity, folder=folder)
        return dict(token=token, account=user, folder=folder, checked=len(mails),
                    total=len(uids), rows=rows, undo=self.undo_info())

    def apply(self, bridge, plan, payload):
        keys, recorded = payload.get("keys"), payload.get("recorded", [])
        require(isinstance(keys, list) and keys and isinstance(recorded, list)
                and all(isinstance(k, str) for k in keys + recorded)
                and len(set(keys)) == len(keys) and set(keys) <= plan["entries"].keys())
        decisions = {k for k in keys if plan["entries"][k]["kind"] != "receipt"}
        require(set(recorded) == decisions, "Confirm each decision is recorded first.")
        items = [plan["entries"][k] for k in keys]
        folder = plan["folder"]
        require(bridge.snapshot() == (plan["version"], plan["uids"]))
        ledger = self.ledger()
        for item in items:
            uid = item["uid"]
            mail = bridge.verify(uid, item, item["seen"])
            result = classify(mail, ledger.get(uid, {}), False)
            require(result and result[0] == item["kind"])
            require(bridge.standalone(item["mid"], uid, mail.own_ref))
        bridge.select(folder)
        for item in items:
            require(not bridge.locate(item["mid"]), "Duplicate in the destination. Exclude it and refresh.")

        batch = dict(folder=folder, token=nonce(), items=[])
        self.history = self.history[-9:] + [batch]
        results = []
        for key, item in zip(keys, items):
            item["verified"] = False
            batch["items"].append(item)
            self.save()  # A lost MOVE response must still be recoverable.
            try:
                bridge.move(item["uid"], "INBOX", folder, item, plan["version"])
            except Exception:
                results.append(dict(key=key, status="verify"))
                break
            item["verified"] = True
            self.save()
            results.append(dict(key=key, status="filed"))
        done = sum(i["verified"] for i in batch["items"])
        return dict(done=done, failed=len(keys)-done, results=results, undo=self.undo_info())

    def undo_info(self):
        if not self.history:
            return None
        batch = self.history[-1]
        return dict(token=batch["token"], count=len(batch["items"]), folder=batch["folder"])

    def undo(self, bridge, payload):
        require(self.history and self.history[-1]["token"] == payload.get("token"),
                "This undo has expired. Refresh to see the last batch.")
        batch = self.history[-1]
        batch["token"] = nonce()
        self.save()
        total = len(batch["items"])
        for item in list(reversed(batch["items"])):
            try:
                self.restore(bridge, batch["folder"], item)
            except Exception:
                break
            batch["items"].remove(item)
            if not batch["items"]:
                self.history.pop()
            self.save()
        remaining = len(batch["items"])
        return dict(done=total-remaining, failed=remaining, undo=self.undo_info())

    def restore(self, bridge, folder, item):
        version = bridge.select(folder)
        filed = bridge.locate(item["mid"])
        bridge.select("INBOX", write=True)
        inbox = bridge.locate(item["mid"])
        if not filed and len(inbox) == 1 and (not item["verified"] or item.get("restoring")):
            # A failed first MOVE must never overwrite a later read in Inbox.
            if item.get("restoring"):
                bridge.set_read(inbox[0], item, item["seen"])
            else:
                bridge.verify(inbox[0], item)
            return
        require(not inbox and len(filed) == 1)
        item["restoring"] = True
        self.save()
        bridge.move(filed[0], folder, "INBOX", item, version, undo=True)

    def save(self):
        self.storage.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile("w", dir=self.storage, delete=False) as handle:
            json.dump(self.history, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(handle.name, self.journal)
