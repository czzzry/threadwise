"""Synthetic IMAP contract. No credentials or network."""
import json
import tempfile
import unittest
from unittest.mock import patch
from email.message import EmailMessage
from pathlib import Path

from src.live_protonmail_client import LiveProtonMailClient
from src.proton_job_cleanup import CleanupError, JobCleanup

WORK = "Folders/Job Stuff"
RECEIPT = "We have received your application for Example Manager."
REJECTION = "We will not be moving forward with your application."
CLOSED = "The position has been closed. Thank you for your application."


class Bridge:
    def __init__(self):
        self.mail = {"INBOX": {}, WORK: {}}
        self.writes = []
        self.version = b"41"
        self.fail_store = False
        self.folders = [WORK, "Labels/EA-Work"]
        self.moves = True
        self.next_uid = 200

    def add(self, uid, body=RECEIPT, sender="no-reply@example.invalid", seen=False, **headers):
        msg = EmailMessage()
        msg["From"] = sender
        msg["Subject"] = headers.pop("Subject", f"Application for Example Role {uid}")
        msg["Message-ID"] = headers.pop("mid", f"<{uid}@example.invalid>")
        msg["Date"] = "Tue, 01 Dec 2026 12:00:00 +0000"
        for key, value in headers.items():
            msg[key] = value
        msg.set_content(body)
        self.mail["INBOX"][str(uid)] = [msg.as_bytes(), {r"\Seen"} if seen else set()]

    def login(self, *_):
        pass

    def logout(self):
        pass

    def capability(self):
        return "OK", [b"IMAP4rev1 MOVE" if self.moves else b"IMAP4rev1"]

    def list(self):
        return "OK", [f'() "/" "{f}"'.encode() for f in self.folders]

    def select(self, box, readonly=True):
        self.box = box.strip('"')
        self.readonly = readonly
        return ("OK", []) if self.box in self.mail else ("NO", [])

    def response(self, key):
        assert key == "UIDVALIDITY"
        return key, [self.version]

    def uid(self, op, *args):
        rows = self.mail[self.box]
        if op == "SEARCH":
            keys = list(rows)
            if args[1] == "HEADER":
                needle = (args[2] + ": " + args[3].strip('"')).encode()
                keys = [k for k in keys if needle.lower() in rows[k][0].lower()]
            return "OK", [" ".join(keys).encode()]
        key = args[0]
        if key not in rows:
            return "OK", [None]
        raw, flags = rows[key]
        if op == "FETCH":
            assert "BODY.PEEK" in args[1]
            return "OK", [(f"1 (UID {key} FLAGS ({' '.join(flags)}) BODY[]<0>".encode(), raw), b")"]
        assert not self.readonly
        self.writes.append((op, self.box, key))
        if op == "MOVE":
            self.next_uid += 1
            self.mail[args[1].strip('"')][str(self.next_uid)] = rows.pop(key)
        elif op == "STORE":
            assert args[2] == r"(\Seen)"
            if self.fail_store:
                return "NO", []
            (flags.add if args[1].startswith("+") else flags.discard)(r"\Seen")
        else:
            raise AssertionError(op)
        return "OK", []


class CleanupTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.imap = Bridge()
        self.client = LiveProtonMailClient(
            "localhost", 1234, "example", "fake", imap_factory=lambda *_: self.imap,
        )
        self.service = self.restart()

    def restart(self):
        return JobCleanup(lambda: self.client, self.root, "test")

    def preview(self):
        return self.service.run({"action": "preview"})

    def apply(self, p, keys=None, recorded=None):
        return self.service.run({"action": "apply", "token": p["token"],
                                 "keys": keys if keys is not None else [x["key"] for x in p["rows"]],
                                 "recorded": recorded or []})

    def test_receipt_only_then_explicit_decision_then_restart_undo(self):
        self.imap.add(1)
        self.imap.add(2, REJECTION, seen=True)
        self.imap.add(3, CLOSED)
        p = self.preview()
        self.assertEqual(p["folder"], WORK)
        self.assertEqual([x["kind"] for x in p["rows"]], ["closed", "rejection", "receipt"])
        self.assertNotIn(RECEIPT, json.dumps(p))
        self.assertEqual(self.imap.writes, [])
        with self.assertRaises(CleanupError):
            self.apply(p)
        self.assertEqual(self.imap.writes, [])
        p = self.preview()
        _, decision, receipt = [r["key"] for r in p["rows"]]
        result = self.apply(p, [receipt, decision], [decision])
        self.assertEqual(result["done"], 2)
        self.assertEqual(list(self.imap.mail["INBOX"]), ["3"])
        self.assertTrue(all(r"\Seen" in flags for _, flags in self.imap.mail[WORK].values()))
        self.assertNotIn("Example Role", "".join(f.read_text() for f in self.root.glob("*.json")))
        with self.assertRaises(CleanupError):
            self.apply(p, [receipt])
        restart = self.restart()
        undo = restart.run({"action": "preview"})["undo"]
        request = {"action": "undo", "token": undo["token"]}
        self.assertEqual(restart.run(request)["done"], 2)
        self.assertFalse(self.imap.mail[WORK])
        self.assertEqual(sorted(bool(f) for _, f in self.imap.mail["INBOX"].values()), [False, False, True])
        with self.assertRaises(CleanupError):
            restart.run(request)

    def test_protect_actionable_mail_even_with_automated_sender(self):
        for i, suffix in enumerate([" Interview invitation", " Take the assessment",
                                    " Can you respond?", " Submit by Friday.", " Feedback from our team",
                                    " Please schedule a call.", " Next steps", " Our job offer",
                                    " We need additional information.", " Click here to verify.",
                                    " Complete the exercise.", " Your application is incomplete."]):
            self.imap.add(i+1, RECEIPT + suffix)
        self.imap.add(30, REJECTION, sender="sam@example.invalid")
        self.imap.add(31, **{"In-Reply-To": "<old@example.invalid>"})
        self.imap.add(32)
        self.imap.mail["INBOX"]["32"][1].add(r"\Flagged")
        self.imap.add(33)
        (self.root / "live_manual_review_ledger.json").write_text(json.dumps({
            "messages": {"33": {"labels": ["EA/NeedsAction"]}}}))
        p = self.preview()
        self.assertEqual([x["kind"] for x in p["rows"]], ["protected"] * 16)
        with self.assertRaises(CleanupError):
            self.apply(p, recorded=[x["key"] for x in p["rows"]])
        self.assertFalse(self.imap.writes)

    def test_block_changes_before_any_write(self):
        for change in ["flag", "uidvalidity", "new", "edited", "duplicate", "tamper", "no-move"]:
            with self.subTest(change=change):
                self.imap = Bridge()
                self.imap.add(1)
                self.imap.add(2)
                p = self.preview()
                if change == "flag":
                    self.imap.mail["INBOX"]["1"][1].add(r"\Seen")
                elif change == "uidvalidity":
                    self.imap.version = b"99"
                elif change == "new":
                    self.imap.add(3, **{"In-Reply-To": "<1@example.invalid>"})
                elif change == "edited":
                    self.imap.add(1, RECEIPT + " Please call.")
                elif change == "duplicate":
                    self.imap.mail[WORK]["70"] = self.imap.mail["INBOX"]["1"]
                elif change == "tamper":
                    p["rows"][0]["key"] = "not-in-plan"
                else:
                    self.imap.moves = False
                with self.assertRaises(CleanupError):
                    self.apply(p)
                self.assertFalse(self.imap.writes)

    def test_only_exact_bridge_self_reference_is_safe(self):
        def bridge_ref(internal_id):
            return f"<{internal_id}@protonmail.internalid>"

        same = bridge_ref("abc-DEF_01==")
        headers = {"X-Pm-Internal-Id": "abc-DEF_01==", "References": same}
        self.imap.add(1, "Thanks for applying for the product manager role.", **headers)
        self.imap.add(2, **{"References": bridge_ref("other"), "X-Pm-Internal-Id": "different"})
        self.imap.add(3, **{"References": same + " <parent@example.invalid>", "X-Pm-Internal-Id": "abc-DEF_01=="})
        self.imap.add(4, **{"References": bridge_ref("untrusted")})
        self.imap.add(5, **{"In-Reply-To": "<parent@example.invalid>", **headers})
        self.imap.add(6, "Thanks for applying for this role. Complete the assessment.")
        self.imap.add(7, "Thanks for applying for this role. Unfortunately we chose a different candidate.")
        p = self.preview()
        self.assertEqual([x["kind"] for x in p["rows"]], ["protected"] * 7)
        for k in ("3", "5"):
            del self.imap.mail["INBOX"][k]
        p = self.preview()
        self.assertEqual([x["kind"] for x in p["rows"]], ["protected"] * 4 + ["receipt"])
        self.assertEqual(self.apply(p, [p["rows"][-1]["key"]])["done"], 1)

    def test_separate_supplier_followup_from_actionable_next_steps(self):
        self.imap.add(1, "Thank you for applying to our firm. We'll be in touch to discuss the next steps soon.")
        self.imap.add(2, "Thank you for applying to our firm. Next steps include an assignment.")
        self.imap.add(3, "We regret to inform you that the position has now been filled.")
        self.imap.add(4, "Thanks for applying to us. We chose to pursue other applicants.")
        self.imap.add(5, "Your application is being reviewed. Schedule an interview.")
        p = self.preview()
        self.assertEqual([r["kind"] for r in p["rows"]],
                         ["protected", "protected", "closed", "protected", "receipt"])
        self.assertFalse(self.imap.writes)

    def test_label_is_not_a_destination(self):
        self.imap.folders = ["Labels/EA-Work"]
        with self.assertRaises(CleanupError):
            self.preview()
        self.assertFalse(self.imap.writes)

    def test_expiry_duplicate_headers_and_thread_outside_preview(self):
        self.imap.add(1, **{"References": "<90@example.invalid>"})
        for uid in range(2, 77):
            self.imap.add(uid, "News", Subject="Non-work")
        self.imap.add(90)
        p = self.preview()
        self.assertEqual((p["checked"], p["total"]), (75, 77))
        with self.assertRaises(CleanupError):
            self.apply(p)
        self.imap.mail["INBOX"].pop("1")
        p = self.preview()
        with patch("src.proton_job_cleanup.time.monotonic", return_value=float("inf")):
            with self.assertRaises(CleanupError):
                self.apply(p)
        self.imap.add(91, mid="<90@example.invalid>")
        self.assertTrue(all(r["kind"] == "protected" for r in self.preview()["rows"]))
        self.assertFalse(self.imap.writes)

    def test_false_receipt_signals_and_html_alternative(self):
        self.imap.add(1, RECEIPT + " Choose a time to meet our team.")
        self.imap.add(2, RECEIPT + " Provide your work samples.")
        self.imap.add(3, RECEIPT + " We would like to speak with you.")
        self.imap.add(4, RECEIPT + " We decided to pursue other applicants.")
        self.imap.add(5, RECEIPT + " Your response is required.")
        self.imap.add(6, RECEIPT + " Sign the agreement.")
        self.imap.add(7, RECEIPT + " Your trial is ready.", sender="no-reply@example.invalid",
                      Subject="Account activation")
        self.imap.add(8)
        from email import policy
        from email.parser import BytesParser
        raw = self.imap.mail["INBOX"]["8"]
        msg = BytesParser(policy=policy.default).parsebytes(raw[0])
        msg.add_alternative("<p>We received your application. Book your interview.</p>", subtype="html")
        raw[0] = msg.as_bytes()
        self.assertEqual([x["kind"] for x in self.preview()["rows"]], ["protected"] * 8)

    def test_undo_refuses_changed_filed_mail(self):
        self.imap.add(1)
        result = self.apply(self.preview())
        self.imap.mail[WORK]["201"][1].add(r"\Flagged")
        undo = self.service.run({"action": "undo", "token": result["undo"]["token"]})
        self.assertEqual((undo["done"], undo["failed"]), (0, 1))
        self.assertFalse(self.imap.mail["INBOX"])
        self.assertEqual(len(self.imap.writes), 2)

    def test_partial_batch_stops_and_recovers_after_restart(self):
        for uid in range(1, 4):
            self.imap.add(uid, seen=uid == 3)
        self.imap.fail_store = True
        result = self.apply(self.preview())
        self.assertEqual((result["done"], result["failed"]), (1, 2))
        self.assertEqual(list(self.imap.mail["INBOX"]), ["1"])
        self.imap.fail_store = False
        restart = self.restart()
        token = restart.run({"action": "preview"})["undo"]["token"]
        self.assertEqual(restart.run({"action": "undo", "token": token})["done"], 2)
        self.assertEqual(sum(bool(x[1]) for x in self.imap.mail["INBOX"].values()), 1)

    def test_failed_seen_is_recoverable(self):
        self.imap.add(1)
        self.imap.fail_store = True
        partial = self.apply(self.preview())
        self.assertEqual((partial["done"], partial["failed"]), (0, 1))
        self.imap.fail_store = False
        self.assertEqual(self.service.run({"action": "undo", "token": partial["undo"]["token"]})["done"], 1)
        self.assertFalse(self.imap.mail[WORK])


class LocalPageTest(unittest.TestCase):
    def test_api_is_local_only_and_preview_is_read_only(self):
        import http.client
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from src.gmail_companion_ui import GmailCompanionApp

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        imap = Bridge()
        imap.add(1)
        client = LiveProtonMailClient("localhost", 1234, "example", "fake", imap_factory=lambda *_: imap)
        app = GmailCompanionApp(Path(tmp.name), proton_storage_dir=Path(tmp.name),
                                proton_client_factory=lambda *_: client)

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                app.handle_request(self)
            do_POST = do_GET

            def log_message(self, *_):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        host = f"127.0.0.1:{server.server_port}"
        conn = http.client.HTTPConnection(host, timeout=3)
        self.addCleanup(conn.close)
        conn.request("GET", "/job-cleanup")
        response = conn.getresponse()
        self.assertEqual(response.status, 200)
        self.assertIn("frame-ancestors 'none'", response.getheader("Content-Security-Policy"))
        self.assertIn("Review job mail", response.read().decode())
        conn.request("GET", "/job-cleanup.js")
        self.assertIn("/api/proton-job-cleanup", conn.getresponse().read().decode())

        def post(origin, payload, expected, target=host):
            conn.request("POST", "/api/proton-job-cleanup", json.dumps(payload),
                         {"Origin": origin, "Host": target, "Content-Type": "application/json"})
            res = conn.getresponse()
            self.assertEqual(res.status, expected)
            self.assertIsNone(res.getheader("Access-Control-Allow-Origin"))
            return json.loads(res.read())

        request = {"action": "preview"}
        post("https://example.invalid", request, 403)
        post("http://example.invalid", request, 403, "example.invalid")
        plan = post("http://" + host, request, 200)
        self.assertEqual(len(plan["rows"]), 1)
        self.assertFalse(imap.writes)
        apply = dict(action="apply", keys=[plan["rows"][0]["key"]], token=plan["token"])
        post("https://example.invalid", apply, 403)
        self.assertFalse(imap.writes)
        self.assertEqual(post("http://" + host, apply, 200)["done"], 1)
        post("http://" + host, apply, 409)
