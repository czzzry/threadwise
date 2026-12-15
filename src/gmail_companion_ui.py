import argparse
import json
import os
import threading
import time
from http.client import HTTPException
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import sys
from urllib.parse import parse_qs, urlparse

from src.attention_feedback import record_attention_feedback
from src.gmail_automation import run_daily_gmail_automation
from src.fixture_classifier import FixtureBatchClassifier
from src.gmail_initial_classifier import configure_initial_classifier
from src.gmail_cli_support import default_gmail_client_factory
from src.gmail_run_control import load_gmail_dashboard_run_status, trigger_dashboard_gmail_check
from src.gmail_coverage import GmailCoverageService
from src.founder_feedback import record_founder_feedback
from src.attention_rules import (
    approve_attention_rule_proposal,
    build_attention_rule_proposal,
    reject_attention_rule_proposal,
)
from src.handled_review_store import HandledReviewStore
from src.live_gmail_client import GMAIL_MODIFY_SCOPE
from src.live_protonmail_client import LiveProtonMailClient, SetupError as ProtonSetupError
from src.live_protonmail_daily_run_cli import run_live_protonmail_daily_batch
from src.proton_review_console import ProtonReviewConsole, render_proton_review_page
from src.proton_job_cleanup import CleanupError, JobCleanup
from src.product_analytics import (
    ANALYTICS_WORKFLOW_VERSION,
    AnonymousDistinctIdStore,
    ProductAnalytics,
    bucket_count,
)
from src.unsubscribe_inventory_store import UnsubscribeInventoryStore
from src.trusted_sender_store import TrustedSenderStore

from src.gmail_companion_rendering import (
    escape_html,
    render_daily_dashboard_page as render_daily_dashboard_page_html,
    render_install_page as render_install_page_html,
    render_panel as render_panel_html,
    render_simulator as render_simulator_html,
    render_unsubscribe_review_page as render_unsubscribe_review_page_html,
    script_safe_json,
    server_origin,
)
from src.gmail_companion_state import (
    build_daily_attention_summary,
    build_unsubscribe_detail,
    find_matching_item,
    find_unsubscribe_candidate,
    first_query_value,
    load_latest_batch,
    load_latest_report,
    selected_context_from_query,
    selected_email_contract,
)
from src.companion_teaching_workflow import CompanionTeachingWorkflow
from src.companion_runtime_state import CompanionRuntimeState
from src.teaching_loop import TeachingLLMError, teaching_llm_status
from src.gmail_teaching_adapter import GmailTeachingAdapter, INBOX_BACKFILL_ESTIMATE_CAP
from src.proton_teaching_adapter import ProtonTeachingAdapter
from src.provider_companion_runtime import (
    CompanionProviderRuntimes,
    GmailCompanionSurface,
    ProtonCompanionSurface,
    ProviderCompanionRuntime,
)


DEFAULT_STORAGE_DIR = Path("data/gmail_fetch")
DEFAULT_CREDENTIALS_DIR = Path("data/gmail_credentials")
# Proton daily runs and the local companion use a dedicated artifact store so
# Proton records cannot enter the Gmail companion queue.
DEFAULT_PROTON_STORAGE_DIR = Path("data/protonmail_fetch")
DEFAULT_PROTON_CREDENTIALS_DIR = Path("data/protonmail_credentials")
DEFAULT_PROTON_ACCOUNT_ID = "founder-proton"
THREADWISE_APP_ICON_PATH = Path("docs/assets/brand/threadwise-app-mark.png")
THREADWISE_APP_ICON_PNG_PATH = Path("docs/assets/brand/threadwise-app-icon.png")
HEALTH_STATUS_SCHEMA_VERSION = 1
HEALTH_STATUS_PATH = "/api/health"
HEALTH_STATUS_SERVICE_ID = "threadwise-gmail-companion"
HEALTH_STATUS_SERVICE_NAME = "Threadwise Gmail Companion"
HEALTH_STATUS_CACHE_SECONDS = 5.0
LIVE_INBOX_RECONCILIATION_MAX_MESSAGES = 500
THREADWISE_APP_VERSION = "0.1.0"


def infer_gmail_account_id(storage_dir: Path) -> str:
    latest_report = load_latest_report(storage_dir)
    if latest_report and latest_report.get("account_id"):
        return latest_report["account_id"]
    latest_batch = load_latest_batch(storage_dir)
    if latest_batch and latest_batch.get("account_id"):
        return latest_batch["account_id"]
    return ""


def default_proton_client_factory(account_id: str, credentials_dir: Path) -> LiveProtonMailClient:
    return LiveProtonMailClient.from_bridge_config(account_id, credentials_dir)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Serve the Gmail companion sidebar prototype backed by stored Gmail artifacts."
    )
    parser.add_argument("--storage-dir", type=Path, default=DEFAULT_STORAGE_DIR)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8021)
    parser.add_argument(
        "--disable-gmail-write-through",
        action="store_true",
        help="Keep all teaching/apply behavior local-only and do not write label changes back to Gmail.",
    )
    parser.add_argument(
        "--disable-gmail-check",
        action="store_true",
        help="Disable Gmail check execution for synthetic-only server configurations.",
    )
    parser.add_argument(
        "--classification-model",
        help=(
            "Explicit OpenAI model for complete initial classification assistance. "
            "No model is selected by default."
        ),
    )
    return parser


def main(argv: list[str] | None = None, stdout=None, server_factory=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    output = stdout or sys.stdout
    server_factory = server_factory or create_server
    server_kwargs = {
        "gmail_write_through_enabled": not args.disable_gmail_write_through,
        "gmail_check_enabled": not args.disable_gmail_check,
    }
    if args.classification_model is not None:
        server_kwargs["classification_model"] = args.classification_model
    server = server_factory(args.host, args.port, args.storage_dir, **server_kwargs)
    try:
        output.write(f"Serving Gmail companion sidebar at http://{args.host}:{server.server_port}\n")
        server.serve_forever()
        return 0
    except KeyboardInterrupt:
        output.write("Stopped Gmail companion sidebar.\n")
        return 0
    finally:
        server.server_close()


def create_server(
    host: str,
    port: int,
    storage_dir: Path,
    *,
    gmail_write_through_enabled: bool = True,
    gmail_check_enabled: bool = True,
    classification_model: str | None = None,
) -> ThreadingHTTPServer:
    selected_model = (
        classification_model
        if classification_model is not None
        else os.environ.get("THREADWISE_CLASSIFICATION_MODEL")
    )
    initial_classifier, initial_classification_status = configure_initial_classifier(
        selected_model,
        deterministic_classifier=FixtureBatchClassifier(
            fixtures_dir=Path("."),
            trusted_personal_senders=TrustedSenderStore(storage_dir).load_or_rebuild(),
        ),
    )
    app = GmailCompanionApp(
        storage_dir=storage_dir,
        gmail_write_through_enabled=gmail_write_through_enabled,
        gmail_check_enabled=gmail_check_enabled,
        live_inbox_reconciliation_enabled=gmail_check_enabled,
        initial_classifier=initial_classifier,
        initial_classification_status=initial_classification_status,
    )

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            app.handle_request(self)

        def do_POST(self) -> None:
            app.handle_request(self)

        def do_OPTIONS(self) -> None:
            app.handle_request(self)

        def log_message(self, format: str, *args) -> None:
            return

    return ThreadingHTTPServer((host, port), Handler)


class GmailCompanionApp:
    def __init__(
        self,
        storage_dir: Path,
        *,
        credentials_dir: Path = DEFAULT_CREDENTIALS_DIR,
        client_secret_path: Path | None = None,
        gmail_client_factory=None,
        gmail_write_through_enabled: bool = True,
        gmail_check_enabled: bool = True,
        live_inbox_reconciliation_enabled: bool = False,
        gmail_run_runner=None,
        attention_model_client: object | None = None,
        analytics: ProductAnalytics | None = None,
        proton_storage_dir: Path = DEFAULT_PROTON_STORAGE_DIR,
        proton_credentials_dir: Path = DEFAULT_PROTON_CREDENTIALS_DIR,
        proton_account_id: str = DEFAULT_PROTON_ACCOUNT_ID,
        proton_client_factory=None,
        proton_review_console: object | None = None,
        proton_run_runner=None,
        gmail_coverage_service: object | None = None,
        initial_classifier: object | None = None,
        initial_classification_status: dict | None = None,
        background_runner=None,
    ) -> None:
        self._storage_dir = storage_dir
        self._credentials_dir = credentials_dir
        self._client_secret_path = client_secret_path
        self._gmail_client_factory = gmail_client_factory or default_gmail_client_factory
        self._gmail_write_through_enabled = gmail_write_through_enabled
        self._gmail_check_enabled = gmail_check_enabled
        self._live_inbox_reconciliation_enabled = live_inbox_reconciliation_enabled
        self._gmail_run_runner = gmail_run_runner
        self._initial_classifier = initial_classifier
        self._initial_classification_status = dict(
            initial_classification_status or {"state": "disabled", "model": ""}
        )
        self._attention_model_client = attention_model_client
        self._analytics = analytics or ProductAnalytics.from_environment()
        self._proton_storage_dir = proton_storage_dir
        self._proton_credentials_dir = proton_credentials_dir
        self._proton_account_id = proton_account_id
        self._proton_client_factory = proton_client_factory or default_proton_client_factory
        self._job_cleanup = JobCleanup(
            lambda: self._proton_client_factory(self._proton_account_id, self._proton_credentials_dir),
            proton_storage_dir,
            proton_account_id,
        )
        self._proton_review_console_instance = proton_review_console
        self._proton_review_console_lock = threading.Lock()
        self._proton_run_runner = proton_run_runner
        self._proton_sync_lock = threading.Lock()
        self._gmail_coverage_service = gmail_coverage_service or GmailCoverageService(
            storage_dir,
            gmail_client_factory=self._gmail_client_factory,
            credentials_dir=self._credentials_dir,
            client_secret_path=self._client_secret_path,
        )
        self._analytics_distinct_ids = AnonymousDistinctIdStore(storage_dir)
        self._unsubscribe_store = UnsubscribeInventoryStore(storage_dir)
        self._handled_review_store = HandledReviewStore(storage_dir)
        self._health_storage_cache: tuple[float, dict] | None = None
        self._health_storage_lock = threading.Lock()
        self._runtime_state = CompanionRuntimeState(
            storage_dir,
            handled_review_store=self._handled_review_store,
            analytics_status=self._analytics.delivery_status,
            live_inbox_ids_loader=self._load_live_inbox_message_ids,
            background_runner=background_runner,
        )
        gmail_teaching_adapter = GmailTeachingAdapter(
            storage_dir,
            credentials_dir=credentials_dir,
            client_secret_path=client_secret_path,
            gmail_client_factory=self._gmail_client_factory,
            write_enabled=gmail_write_through_enabled,
        )
        gmail_teaching_workflow = CompanionTeachingWorkflow(
            storage_dir,
            write_through=gmail_teaching_adapter.apply,
            preflight=gmail_teaching_adapter.preflight,
        )
        proton_teaching_adapter = ProtonTeachingAdapter(self._proton_console)
        proton_teaching_workflow = CompanionTeachingWorkflow(
            proton_storage_dir,
            write_through=proton_teaching_adapter.apply,
            preflight=proton_teaching_adapter.preflight,
        )
        self._provider_runtimes = CompanionProviderRuntimes(
            [
                ProviderCompanionRuntime(
                    provider="gmail",
                    workflow=gmail_teaching_workflow,
                    teaching_adapter=gmail_teaching_adapter,
                    surface=GmailCompanionSurface(self._runtime_state),
                ),
                ProviderCompanionRuntime(
                    provider="protonmail",
                    workflow=proton_teaching_workflow,
                    teaching_adapter=proton_teaching_adapter,
                    surface=ProtonCompanionSurface(self._proton_console),
                ),
            ]
        )

    def handle_request(self, handler: BaseHTTPRequestHandler) -> None:
        parsed = urlparse(handler.path)
        if parsed.path in ("/job-cleanup", "/job-cleanup.js", "/api/proton-job-cleanup"):
            self._serve_job_cleanup(handler, parsed.path)
            return
        if handler.command == "OPTIONS":
            self._write_cors_preflight(handler)
            return

        if handler.command == "GET" and parsed.path == "/":
            encoded = self.render_daily_dashboard_page().encode("utf-8")
            handler.send_response(HTTPStatus.OK)
            handler.send_header("Content-Type", "text/html; charset=utf-8")
            handler.send_header("Content-Length", str(len(encoded)))
            self._write_cors_headers(handler)
            handler.end_headers()
            handler.wfile.write(encoded)
            return

        if handler.command == "GET" and parsed.path == "/install":
            encoded = self.render_install_page(handler.headers.get("Host", "")).encode("utf-8")
            handler.send_response(HTTPStatus.OK)
            handler.send_header("Content-Type", "text/html; charset=utf-8")
            handler.send_header("Content-Length", str(len(encoded)))
            self._write_cors_headers(handler)
            handler.end_headers()
            handler.wfile.write(encoded)
            return

        if handler.command == "GET" and parsed.path == "/daily-dashboard":
            encoded = self.render_daily_dashboard_page().encode("utf-8")
            handler.send_response(HTTPStatus.OK)
            handler.send_header("Content-Type", "text/html; charset=utf-8")
            handler.send_header("Content-Length", str(len(encoded)))
            self._write_cors_headers(handler)
            handler.end_headers()
            handler.wfile.write(encoded)
            return

        if handler.command == "GET" and parsed.path == "/proton-review":
            try:
                state = self.proton_review_state()
                self._capture_workflow_event(
                    handler,
                    "proton review opened",
                    {
                        "surface": "proton_review",
                        "queue_size_bucket": bucket_count(state.get("remaining_count", 0)),
                    },
                )
                encoded = render_proton_review_page(state).encode("utf-8")
            except (OSError, ValueError, RuntimeError, ProtonSetupError) as exc:
                self._capture_workflow_event(
                    handler,
                    "proton review failed",
                    {
                        "surface": "proton_review",
                        "decision_type": "open",
                        "error_category": "provider_write_error",
                    },
                )
                encoded = render_proton_review_page({
                    "remaining_count": 0,
                    "reviewed_count": 0,
                    "current": None,
                    "allowed_labels": [],
                }).replace(
                    "Nothing else needs a double check",
                    "Proton review is not available",
                ).replace(
                    "Threadwise will not re-offer the messages you reviewed in this console.",
                    escape_html(str(exc)),
                ).encode("utf-8")
            handler.send_response(HTTPStatus.OK)
            handler.send_header("Content-Type", "text/html; charset=utf-8")
            handler.send_header("Content-Length", str(len(encoded)))
            self._write_cors_headers(handler)
            handler.end_headers()
            handler.wfile.write(encoded)
            return

        if handler.command == "GET" and parsed.path in {
            "/assets/brand/threadwise-app-mark.png",
            "/assets/brand/threadwise-app-icon.png",
        }:
            is_mark = parsed.path.endswith("threadwise-app-mark.png")
            icon_path = THREADWISE_APP_ICON_PATH if is_mark else THREADWISE_APP_ICON_PNG_PATH
            if not icon_path.exists():
                self._write_json(handler, HTTPStatus.NOT_FOUND, {"error": "Brand icon not found"})
                return
            encoded = icon_path.read_bytes()
            handler.send_response(HTTPStatus.OK)
            handler.send_header("Content-Type", "image/png")
            handler.send_header("Content-Length", str(len(encoded)))
            self._write_cors_headers(handler)
            handler.end_headers()
            handler.wfile.write(encoded)
            return

        if handler.command == "GET" and parsed.path == "/api/selected-email-contract":
            encoded = json.dumps(selected_email_contract()).encode("utf-8")
            handler.send_response(HTTPStatus.OK)
            handler.send_header("Content-Type", "application/json")
            handler.send_header("Content-Length", str(len(encoded)))
            self._write_cors_headers(handler)
            handler.end_headers()
            handler.wfile.write(encoded)
            return

        if handler.command == "GET" and parsed.path == HEALTH_STATUS_PATH:
            encoded = json.dumps(self.health_status(handler)).encode("utf-8")
            handler.send_response(HTTPStatus.OK)
            handler.send_header("Content-Type", "application/json")
            handler.send_header("Content-Length", str(len(encoded)))
            self._write_cors_headers(handler)
            handler.end_headers()
            handler.wfile.write(encoded)
            return

        if handler.command == "GET" and parsed.path == "/api/sidebar-state":
            selected_context = selected_context_from_query(parse_qs(parsed.query))
            encoded = json.dumps(self.sidebar_state(selected_context)).encode("utf-8")
            handler.send_response(HTTPStatus.OK)
            handler.send_header("Content-Type", "application/json")
            handler.send_header("Content-Length", str(len(encoded)))
            self._write_cors_headers(handler)
            handler.end_headers()
            handler.wfile.write(encoded)
            return

        if handler.command == "GET" and parsed.path == "/api/harness-state":
            selected_context = selected_context_from_query(parse_qs(parsed.query))
            encoded = json.dumps(self.harness_state(selected_context)).encode("utf-8")
            handler.send_response(HTTPStatus.OK)
            handler.send_header("Content-Type", "application/json")
            handler.send_header("Content-Length", str(len(encoded)))
            self._write_cors_headers(handler)
            handler.end_headers()
            handler.wfile.write(encoded)
            return

        if handler.command == "POST" and parsed.path == "/api/teach-preview":
            try:
                payload = self._read_json_body(handler)
                response = self.teach_preview_initial(
                    payload,
                    analytics_distinct_id=self._analytics_distinct_id_from_request(handler),
                )
                return self._write_json(handler, HTTPStatus.OK, response)
            except TeachingLLMError as exc:
                self._capture_workflow_event(
                    handler,
                    "teach/fix failed",
                    {"surface": "gmail_companion", "error_category": exc.category},
                )
                return self._write_json(handler, exc.response_status, exc.public_payload())
            except (KeyError, ValueError, HTTPException) as exc:
                self._capture_workflow_event(
                    handler,
                    "teach/fix failed",
                    {"surface": "gmail_companion", "error_category": "invalid_request"},
                )
                return self._write_json(handler, HTTPStatus.BAD_REQUEST, {"error": str(exc)})

        if handler.command == "POST" and parsed.path == "/api/teach-preview-impact":
            try:
                payload = self._read_json_body(handler)
                response = self.teach_preview_impact(payload)
                return self._write_json(handler, HTTPStatus.OK, response)
            except (KeyError, ValueError, HTTPException) as exc:
                self._capture_workflow_event(
                    handler,
                    "teach/fix failed",
                    {"surface": "gmail_companion", "error_category": "teaching_model_error"},
                )
                return self._write_json(handler, HTTPStatus.BAD_REQUEST, {"error": str(exc)})

        if handler.command == "POST" and parsed.path == "/api/teach-apply":
            try:
                payload = self._read_json_body(handler)
                response = self.teach_apply(
                    payload,
                    analytics_distinct_id=self._analytics_distinct_id_from_request(handler),
                )
                return self._write_json(handler, HTTPStatus.OK, response)
            except (KeyError, ValueError, HTTPException) as exc:
                self._capture_workflow_event(
                    handler,
                    "teach/fix failed",
                    {"surface": "gmail_companion", "error_category": "provider_write_error"},
                )
                return self._write_json(handler, HTTPStatus.BAD_REQUEST, {"error": str(exc)})

        if handler.command == "POST" and parsed.path == "/api/provider-write-retry":
            try:
                payload = self._read_json_body(handler)
                activity = self._provider_runtime_for_payload(payload).retry_write()
                return self._write_json(handler, HTTPStatus.OK, {"activity": activity})
            except (KeyError, ValueError, HTTPException) as exc:
                return self._write_json(handler, HTTPStatus.BAD_REQUEST, {"error": str(exc)})

        if handler.command == "POST" and parsed.path == "/api/analytics/capture":
            try:
                payload = self._read_json_body(handler)
                captured = self._analytics.capture(
                    distinct_id=self._analytics_distinct_id_from_request(handler),
                    event=payload["event"],
                    properties=payload["properties"],
                )
                return self._write_json(handler, HTTPStatus.ACCEPTED, {"captured": captured})
            except (KeyError, ValueError, HTTPException) as exc:
                return self._write_json(handler, HTTPStatus.BAD_REQUEST, {"error": str(exc)})

        if handler.command == "POST" and parsed.path == "/api/handled-review-acknowledge":
            try:
                payload = self._read_json_body(handler)
                response = self.acknowledge_handled_review(payload)
                return self._write_json(handler, HTTPStatus.OK, response)
            except (KeyError, ValueError, HTTPException) as exc:
                return self._write_json(handler, HTTPStatus.BAD_REQUEST, {"error": str(exc)})

        if handler.command == "POST" and parsed.path == "/api/teach-exclude":
            try:
                payload = self._read_json_body(handler)
                response = self.teach_exclude(payload)
                return self._write_json(handler, HTTPStatus.OK, response)
            except (KeyError, ValueError, HTTPException) as exc:
                return self._write_json(handler, HTTPStatus.BAD_REQUEST, {"error": str(exc)})

        if handler.command == "POST" and parsed.path == "/api/teach-amendment":
            try:
                payload = self._read_json_body(handler)
                response = self.teach_amendment(payload)
                return self._write_json(handler, HTTPStatus.OK, response)
            except (KeyError, ValueError, HTTPException) as exc:
                return self._write_json(handler, HTTPStatus.BAD_REQUEST, {"error": str(exc)})

        if handler.command == "POST" and parsed.path == "/api/attention-feedback":
            try:
                payload = self._read_request_payload(handler)
                response = self.attention_feedback(payload)
                return self._write_json(handler, HTTPStatus.OK, response)
            except (KeyError, ValueError, HTTPException, json.JSONDecodeError) as exc:
                return self._write_json(handler, HTTPStatus.BAD_REQUEST, {"error": str(exc)})

        if handler.command == "POST" and parsed.path == "/api/founder-feedback":
            try:
                payload = self._read_request_payload(handler)
                response = self.founder_feedback(payload)
                return self._write_json(handler, HTTPStatus.OK, response)
            except (KeyError, ValueError, HTTPException, json.JSONDecodeError) as exc:
                return self._write_json(handler, HTTPStatus.BAD_REQUEST, {"error": str(exc)})

        if handler.command == "POST" and parsed.path == "/api/gmail-check-run":
            try:
                payload = self._read_request_payload(handler)
                response = self.trigger_gmail_check(payload)
                return self._write_json(handler, HTTPStatus.OK, response)
            except (KeyError, ValueError, HTTPException, json.JSONDecodeError) as exc:
                return self._write_json(handler, HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            except Exception as exc:
                return self._write_json(handler, HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})

        if handler.command == "POST" and parsed.path == "/api/gmail-coverage-check":
            try:
                payload = self._read_request_payload(handler)
                response = self.check_gmail_coverage(payload)
                return self._write_json(handler, HTTPStatus.OK, response)
            except (KeyError, ValueError, HTTPException, json.JSONDecodeError) as exc:
                return self._write_json(handler, HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            except Exception as exc:
                return self._write_json(handler, HTTPStatus.SERVICE_UNAVAILABLE, {"error": str(exc)})

        if handler.command == "POST" and parsed.path == "/api/provider-coverage-check":
            try:
                payload = self._read_request_payload(handler)
                response = self.check_provider_coverage(payload)
                return self._write_json(handler, HTTPStatus.OK, response)
            except (KeyError, ValueError, HTTPException, json.JSONDecodeError) as exc:
                return self._write_json(handler, HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            except Exception as exc:
                return self._write_json(handler, HTTPStatus.SERVICE_UNAVAILABLE, {"error": str(exc)})

        if handler.command == "POST" and parsed.path == "/api/provider-sync-run":
            try:
                payload = self._read_request_payload(handler)
                response = self.trigger_provider_sync(
                    payload,
                    analytics_distinct_id=self._analytics_distinct_id_from_request(handler),
                )
                return self._write_json(handler, HTTPStatus.OK, response)
            except (KeyError, ValueError, HTTPException, json.JSONDecodeError) as exc:
                return self._write_json(handler, HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            except Exception as exc:
                return self._write_json(handler, HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})

        if handler.command == "POST" and parsed.path == "/api/attention-rule-proposal/preview":
            try:
                payload = self._read_request_payload(handler)
                response = self.preview_attention_rule_proposal(payload)
                return self._write_json(handler, HTTPStatus.OK, response)
            except (KeyError, ValueError, HTTPException, json.JSONDecodeError) as exc:
                return self._write_json(handler, HTTPStatus.BAD_REQUEST, {"error": str(exc)})

        if handler.command == "POST" and parsed.path == "/api/attention-rule-proposal/review":
            try:
                payload = self._read_request_payload(handler)
                response = self.review_attention_rule_proposal(payload)
                return self._write_json(handler, HTTPStatus.OK, response)
            except (KeyError, ValueError, HTTPException, json.JSONDecodeError) as exc:
                return self._write_json(handler, HTTPStatus.BAD_REQUEST, {"error": str(exc)})

        if handler.command == "POST" and parsed.path == "/api/proton-review/acknowledge":
            try:
                payload = self._read_json_body(handler)
                response = self._proton_console().acknowledge(
                    str(payload.get("message_id") or ""),
                    str(payload.get("note") or ""),
                )
                self._capture_workflow_event(
                    handler,
                    "proton review completed",
                    {
                        "surface": "proton_review",
                        "decision_type": "looks_right",
                        "queue_size_bucket": bucket_count(response.get("remaining_count", 0)),
                        "provider_verified": False,
                    },
                )
                return self._write_json(handler, HTTPStatus.OK, response)
            except (KeyError, ValueError, RuntimeError, ProtonSetupError) as exc:
                self._capture_workflow_event(
                    handler,
                    "proton review failed",
                    {
                        "surface": "proton_review",
                        "decision_type": "looks_right",
                        "error_category": "invalid_request" if isinstance(exc, (KeyError, ValueError)) else "provider_write_error",
                    },
                )
                return self._write_json(handler, HTTPStatus.BAD_REQUEST, {"error": str(exc)})

        if handler.command == "POST" and parsed.path == "/api/proton-review/apply-suggested":
            try:
                payload = self._read_json_body(handler)
                response = self._proton_console().apply_suggested(str(payload.get("message_id") or ""))
                self._capture_workflow_event(
                    handler,
                    "proton review completed",
                    {
                        "surface": "proton_review",
                        "decision_type": "looks_right",
                        "queue_size_bucket": bucket_count(response.get("remaining_count", 0)),
                        "provider_verified": True,
                    },
                )
                return self._write_json(handler, HTTPStatus.OK, response)
            except (KeyError, ValueError, RuntimeError, ProtonSetupError) as exc:
                self._capture_workflow_event(
                    handler,
                    "proton review failed",
                    {
                        "surface": "proton_review",
                        "decision_type": "looks_right",
                        "error_category": "invalid_request" if isinstance(exc, (KeyError, ValueError)) else "provider_write_error",
                    },
                )
                return self._write_json(handler, HTTPStatus.BAD_REQUEST, {"error": str(exc)})

        if handler.command == "POST" and parsed.path == "/api/proton-review/apply-primary":
            try:
                payload = self._read_json_body(handler)
                response = self._proton_console().apply_primary(str(payload.get("message_id") or ""))
                self._capture_workflow_event(
                    handler,
                    "proton review completed",
                    {
                        "surface": "proton_review",
                        "decision_type": "approve",
                        "queue_size_bucket": bucket_count(response.get("remaining_count", 0)),
                        "provider_verified": True,
                    },
                )
                return self._write_json(handler, HTTPStatus.OK, response)
            except (KeyError, ValueError, RuntimeError, ProtonSetupError) as exc:
                self._capture_workflow_event(
                    handler,
                    "proton review failed",
                    {
                        "surface": "proton_review",
                        "decision_type": "approve",
                        "error_category": "invalid_request" if isinstance(exc, (KeyError, ValueError)) else "provider_write_error",
                    },
                )
                return self._write_json(handler, HTTPStatus.BAD_REQUEST, {"error": str(exc)})

        if handler.command == "POST" and parsed.path == "/api/proton-review/apply-label":
            try:
                payload = self._read_json_body(handler)
                response = self._proton_console().apply_label(
                    str(payload.get("message_id") or ""),
                    str(payload.get("internal_label") or ""),
                    str(payload.get("note") or ""),
                )
                self._capture_workflow_event(
                    handler,
                    "proton review completed",
                    {
                        "surface": "proton_review",
                        "decision_type": "add_label",
                        "queue_size_bucket": bucket_count(response.get("remaining_count", 0)),
                        "provider_verified": True,
                    },
                )
                return self._write_json(handler, HTTPStatus.OK, response)
            except (KeyError, ValueError, RuntimeError, ProtonSetupError) as exc:
                self._capture_workflow_event(
                    handler,
                    "proton review failed",
                    {
                        "surface": "proton_review",
                        "decision_type": "add_label",
                        "error_category": "invalid_request" if isinstance(exc, (KeyError, ValueError)) else "provider_write_error",
                    },
                )
                return self._write_json(handler, HTTPStatus.BAD_REQUEST, {"error": str(exc)})

        self._write_json(handler, HTTPStatus.NOT_FOUND, {"error": "Not found"})

    def _serve_job_cleanup(self, handler, path):
        # This page never opts into the extension's shared wildcard CORS policy.
        host = f"127.0.0.1:{handler.server.server_port}"
        status = HTTPStatus.FORBIDDEN
        content_type = "application/json"
        data = {"error": "Open Review job mail from the local Threadwise companion."}
        body = None
        if handler.headers.get("Host") == host and handler.client_address[0] == "127.0.0.1":
            if handler.command == "GET" and path in ("/job-cleanup", "/job-cleanup.js"):
                js = path.endswith(".js")
                asset = "proton_job_cleanup.js" if js else "proton_job_cleanup.html"
                body = Path(__file__).with_name(asset).read_bytes()
                content_type = "text/javascript" if js else "text/html"
                status = HTTPStatus.OK
            elif (handler.command == "POST" and path == "/api/proton-job-cleanup"
                    and handler.headers.get("Origin") == f"http://{host}"
                    and handler.headers.get_content_type() == "application/json"):
                try:
                    size = int(handler.headers.get("Content-Length", "0"))
                    if not 0 < size <= 16384:
                        raise CleanupError("Invalid request size.")
                    data = self._job_cleanup.run(self._read_json_body(handler))
                    status = HTTPStatus.OK
                except CleanupError as error:
                    status, data = HTTPStatus.CONFLICT, {"error": str(error)}
                except Exception:
                    status = HTTPStatus.SERVICE_UNAVAILABLE
                    data = {"error": "Check Bridge and refresh. Review the last batch before retrying."}
        if body is None:
            body = json.dumps(data).encode()
        handler.send_response(status)
        handler.send_header("Content-Type", content_type + "; charset=utf-8")
        handler.send_header("Content-Length", str(len(body)))
        handler.send_header("Cache-Control", "no-store")
        handler.send_header("X-Content-Type-Options", "nosniff")
        handler.send_header("Referrer-Policy", "no-referrer")
        handler.send_header("Content-Security-Policy", "default-src 'none'; script-src 'self'; "
                            "style-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'")
        handler.end_headers()
        handler.wfile.write(body)

    def _read_json_body(self, handler: BaseHTTPRequestHandler) -> dict:
        content_length = int(handler.headers.get("Content-Length", "0") or "0")
        raw = handler.rfile.read(content_length) if content_length else b"{}"
        payload = json.loads(raw.decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("JSON body must be an object.")
        return payload

    def _proton_console(self):
        with self._proton_review_console_lock:
            if self._proton_review_console_instance is None:
                proton_client = self._proton_client_factory(
                    self._proton_account_id,
                    self._proton_credentials_dir,
                )
                self._proton_review_console_instance = ProtonReviewConsole(
                    proton_client=proton_client,
                    classification_ledger_path=self._proton_storage_dir / "live_manual_review_ledger.json",
                    review_state_path=self._proton_storage_dir / "review_console_state.json",
                )
            return self._proton_review_console_instance

    def proton_review_state(self) -> dict:
        return self._proton_console().state()

    def _read_request_payload(self, handler: BaseHTTPRequestHandler) -> dict:
        content_length = int(handler.headers.get("Content-Length", "0") or "0")
        raw = handler.rfile.read(content_length) if content_length else b"{}"
        content_type = handler.headers.get("Content-Type", "")
        if "application/x-www-form-urlencoded" in content_type:
            parsed = parse_qs(raw.decode("utf-8"), keep_blank_values=True)
            return {key: values[-1] if values else "" for key, values in parsed.items()}
        payload = json.loads(raw.decode("utf-8") or "{}")
        if not isinstance(payload, dict):
            raise ValueError("Request body must be an object.")
        return payload

    def _analytics_distinct_id_from_request(self, handler: BaseHTTPRequestHandler) -> str:
        supplied = (handler.headers.get("X-PostHog-Distinct-Id") or "").strip()
        if supplied:
            return self._analytics_distinct_ids.remember(supplied)
        return self._analytics_distinct_ids.get_or_create()

    def _capture_workflow_event(
        self,
        handler: BaseHTTPRequestHandler | None,
        event: str,
        properties: dict[str, object],
        distinct_id: str | None = None,
    ) -> None:
        """Capture coarse workflow telemetry without allowing analytics to break the product."""
        try:
            distinct_id = distinct_id or (
                self._analytics_distinct_id_from_request(handler)
                if handler is not None
                else self._analytics_distinct_ids.get_or_create()
            )
            self._analytics.capture(
                distinct_id=distinct_id,
                event=event,
                properties={
                    "app_version": THREADWISE_APP_VERSION,
                    "workflow_version": ANALYTICS_WORKFLOW_VERSION,
                    "source": "companion_service",
                    **properties,
                },
            )
        except Exception:
            return

    def _write_json(self, handler: BaseHTTPRequestHandler, status: HTTPStatus, payload: dict) -> None:
        encoded = json.dumps(payload).encode("utf-8")
        handler.send_response(status)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(encoded)))
        self._write_cors_headers(handler)
        handler.end_headers()
        handler.wfile.write(encoded)

    def _write_cors_headers(self, handler: BaseHTTPRequestHandler) -> None:
        handler.send_header("Access-Control-Allow-Origin", "*")
        handler.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        handler.send_header("Access-Control-Allow-Headers", "Content-Type, X-PostHog-Distinct-Id")
        handler.send_header("Access-Control-Allow-Private-Network", "true")

    def _write_cors_preflight(self, handler: BaseHTTPRequestHandler) -> None:
        handler.send_response(HTTPStatus.NO_CONTENT)
        self._write_cors_headers(handler)
        handler.send_header("Content-Length", "0")
        handler.end_headers()

    def health_status(self, handler: BaseHTTPRequestHandler | None = None) -> dict:
        classification_status = dict(self._initial_classification_status)
        return {
            "schema_version": HEALTH_STATUS_SCHEMA_VERSION,
            "service_id": HEALTH_STATUS_SERVICE_ID,
            "service_name": HEALTH_STATUS_SERVICE_NAME,
            "status": (
                "not-ready"
                if classification_status.get("state") == "not-ready"
                else "ready"
            ),
            "bound_origin": self._bound_origin(handler),
            "dashboard_path": "/daily-dashboard#run-gmail-check",
            "health_path": HEALTH_STATUS_PATH,
            "analytics_enabled": self._analytics.enabled,
            "analytics": self._analytics.delivery_status(),
            "initial_classification": classification_status,
            "llm_review": teaching_llm_status(),
            "storage_summary": self._cached_storage_summary(),
            "capabilities": [
                "sidebar-state",
                "daily-dashboard",
                "gmail-check",
                "provider-sync",
                "attention-feedback",
                "proton-review",
            ],
        }

    def _bound_origin(self, handler: BaseHTTPRequestHandler | None = None) -> str:
        if handler is not None:
            host_header = handler.headers.get("Host", "")
            if host_header:
                return server_origin(host_header)
            server_address = getattr(handler.server, "server_address", None)
            if isinstance(server_address, tuple) and len(server_address) >= 2:
                host, port = server_address[0], server_address[1]
                host = host or "127.0.0.1"
                return server_origin(f"{host}:{port}")
        return server_origin("127.0.0.1:8021")

    def _cached_storage_summary(self) -> dict:
        now = time.monotonic()
        with self._health_storage_lock:
            if self._health_storage_cache is not None:
                created_at, payload = self._health_storage_cache
                if now - created_at <= HEALTH_STATUS_CACHE_SECONDS:
                    return payload
            payload = self._storage_summary()
            self._health_storage_cache = (time.monotonic(), payload)
            return payload

    def _storage_summary(self) -> dict:
        batches_dir = self._storage_dir / "batches"
        reports_dir = self._storage_dir / "reports"
        fetch_failures_dir = self._storage_dir / "fetch_failures"
        return {
            "storage_dir_name": self._storage_dir.name,
            "storage_dir_exists": self._storage_dir.exists(),
            "batches_dir_exists": batches_dir.exists(),
            "batch_count": len(list(batches_dir.glob("*.json"))) if batches_dir.exists() else 0,
            "reports_dir_exists": reports_dir.exists(),
            "report_count": len(list(reports_dir.glob("*_daily_report.json"))) if reports_dir.exists() else 0,
            "fetch_failures_dir_exists": fetch_failures_dir.exists(),
            "fetch_failure_count": len(list(fetch_failures_dir.glob("*.json"))) if fetch_failures_dir.exists() else 0,
        }


    def _load_live_inbox_message_ids(self) -> set[str] | None:
        if not self._live_inbox_reconciliation_enabled:
            return None
        latest_batch = load_latest_batch(self._storage_dir) or {}
        account_id = str(latest_batch.get("account_id") or "")
        if not account_id:
            return None
        try:
            gmail_client = self._gmail_client_factory(
                account_id,
                self._credentials_dir,
                self._client_secret_path,
                GMAIL_MODIFY_SCOPE,
            )
            message_ids = {
                str(message_id)
                for message_id in gmail_client.search_message_ids(
                    "in:inbox",
                    LIVE_INBOX_RECONCILIATION_MAX_MESSAGES,
                )
                if message_id
            }
        except Exception:
            return None
        return message_ids











    def sidebar_state(self, selected_context: dict | None) -> dict:
        return self._provider_runtime_for_payload(
            {"selected_context": selected_context or {}}
        ).sidebar(selected_context)

    def harness_state(self, selected_context: dict | None) -> dict:
        return self._provider_runtime_for_payload(
            {"selected_context": selected_context or {}}
        ).harness(selected_context)


    def acknowledge_handled_review(self, payload: dict) -> dict:
        return self._runtime_state.acknowledge_handled_review(payload)


    def teach_preview(self, payload: dict) -> dict:
        return self._finish_teach_preview_impact(self._build_teach_preview(payload))

    def teach_preview_initial(
        self,
        payload: dict,
        *,
        analytics_distinct_id: str | None = None,
    ) -> dict:
        self._capture_workflow_event(
            None,
            "teach/fix flow started",
            {
                "surface": "gmail_companion",
                "provider": self._provider_from_payload(payload),
            },
            distinct_id=analytics_distinct_id,
        )
        preview = self._build_teach_preview(payload, include_existing_impact=False)
        preview["inbox_backfill"] = {
            "state": "working",
            "available": None,
            "estimated_count": 0,
            "is_capped": False,
            "requires_confirmation": False,
            "query": "",
            "matches": [],
        }
        self._capture_workflow_event(
            None,
            "teach/fix preview shown",
            {
                "surface": "gmail_companion",
                "provider": self._provider_from_payload(payload),
                "preview_outcome": "ready",
            },
            distinct_id=analytics_distinct_id,
        )
        return preview

    def teach_preview_impact(self, payload: dict) -> dict:
        runtime = self._provider_runtime_for_payload(payload)
        completed = runtime.finish_preview_impact(payload.get("preview"))
        completed = self._finish_teach_preview_impact(completed)
        completed["inbox_backfill"]["state"] = "ready"
        return completed

    def _build_teach_preview(self, payload: dict, *, include_existing_impact: bool = True) -> dict:
        return self._provider_runtime_for_payload(payload).build_preview(
            payload,
            include_existing_impact=include_existing_impact,
        )

    def _finish_teach_preview_impact(self, preview: dict) -> dict:
        runtime = self._provider_runtime_for_payload({"preview": preview})
        preview["inbox_backfill"] = runtime.preview_backfill(preview)
        remote_matches = list(preview["inbox_backfill"].get("matches") or [])
        existing_items = list(preview.get("impact", {}).get("matching_existing_items") or [])
        if preview["inbox_backfill"].get("available"):
            # Gmail is authoritative for actionable backfill. Local snapshots are
            # retained as learning history, but may contain messages since deleted
            # from the mailbox and must not inflate the preview or be mutated.
            existing_items = []
        combined_by_id = {
            str(item.get("message_id") or ""): item
            for item in [*existing_items, *remote_matches]
            if item.get("message_id")
        }
        combined_items = list(combined_by_id.values())
        combined_was_capped = len(combined_items) > INBOX_BACKFILL_ESTIMATE_CAP
        reviewed_items = combined_items[:INBOX_BACKFILL_ESTIMATE_CAP]
        preview["impact"]["matching_existing_items"] = reviewed_items
        preview["impact"]["matching_existing_examples"] = reviewed_items[:5]
        preview["impact"]["matching_existing_count"] = len(reviewed_items)
        preview["structured_rule"]["applies_to_existing_count"] = len(reviewed_items)
        preview["inbox_backfill"]["is_capped"] = bool(
            preview["inbox_backfill"].get("is_capped") or combined_was_capped
        )
        preview["inbox_backfill"]["requires_confirmation"] = bool(
            preview["inbox_backfill"].get("requires_confirmation") or combined_was_capped
        )
        return preview

    def teach_apply(self, payload: dict, *, analytics_distinct_id: str | None = None) -> dict:
        retry_count = payload.get("retry_count", 0)
        if isinstance(retry_count, int) and retry_count > 0:
            self._capture_workflow_event(
                None,
                "teach/fix retry clicked",
                {"surface": "gmail_companion", "retry_count": min(retry_count, 100)},
                distinct_id=analytics_distinct_id,
            )
        defer_provider_write = bool(payload.get("defer_provider_write")) and payload.get("mode") != "save-future-rule"
        provider = self._provider_from_payload(payload)
        runtime = self._provider_runtime_for_payload(payload)
        workflow_result = runtime.apply(
            payload,
            defer_provider_write=defer_provider_write,
        )
        distinct_id = analytics_distinct_id or self._analytics_distinct_ids.get_or_create()
        refreshed = None
        if defer_provider_write and workflow_result.write_request is not None:
            complete_write = lambda: self._complete_deferred_teaching_write(
                workflow_result.write_request,
                distinct_id,
                runtime,
            )
            refreshed = runtime.submit_deferred_write(
                complete_write,
                workflow_result.selected_context,
            )
        else:
            self._capture_label_write_outcomes(
                distinct_id,
                workflow_result.response["mode"],
                workflow_result.write_summary,
            )
        runtime.after_apply(workflow_result.selected_context)
        self._capture_workflow_event(
            None,
            "teach/fix completed",
            {
                "surface": "gmail_companion",
                "provider": provider,
                "flow_outcome": "completed",
            },
            distinct_id=analytics_distinct_id,
        )
        refreshed = refreshed or runtime.sidebar(workflow_result.selected_context)
        return {
            **workflow_result.response,
            "sidebar_state": refreshed,
        }

    def _complete_deferred_teaching_write(self, request, distinct_id: str, runtime) -> dict:
        summary = runtime.complete_deferred_write(request)
        self._capture_label_write_outcomes(distinct_id, request.mode, summary)
        runtime.after_write()
        return summary

    def _provider_from_payload(self, payload: dict) -> str:
        return self._provider_runtime_for_payload(payload).provider

    def _provider_runtime_for_payload(self, payload: dict) -> ProviderCompanionRuntime:
        return self._provider_runtimes.for_payload(payload)

    def _capture_label_write_outcomes(
        self,
        distinct_id: str,
        mode: str,
        write_summary: dict,
    ) -> None:
        if write_summary.get("mode") in {"disabled", "no-gmail-write-future-rule-only"}:
            return
        rule_scope = {
            "current-only": "current_email",
            "matching-existing": "included_existing",
            "apply-included": "included_existing",
            "save-future-rule": "future_email",
            "future-only": "future_email",
        }.get(mode, "current_email")
        common = {
            "app_version": THREADWISE_APP_VERSION,
            "workflow_version": ANALYTICS_WORKFLOW_VERSION,
            "source": "companion_service",
            "rule_scope": rule_scope,
            "retry_count": 0,
        }
        messages_written = int(write_summary.get("messages_written") or 0)
        failed_count = int(write_summary.get("label_write_failed") or 0)
        if messages_written:
            self._analytics.capture(
                distinct_id=distinct_id,
                event="label write completed",
                properties={**common, "write_count_bucket": bucket_count(messages_written)},
            )
        if failed_count or write_summary.get("mode") == "gmail-write-failed":
            error_category = (
                "gmail_client_initialization"
                if write_summary.get("mode") == "gmail-write-failed"
                else "provider_write_error"
            )
            self._analytics.capture(
                distinct_id=distinct_id,
                event="label write failed",
                properties={**common, "error_category": error_category},
            )

    def teach_exclude(self, payload: dict) -> dict:
        selected_context = payload.get("selected_context") or {}
        return {
            **self._provider_runtime_for_payload(payload).exclude_match(payload),
            "sidebar_state": self.sidebar_state(selected_context),
        }

    def teach_amendment(self, payload: dict) -> dict:
        selected_context = payload.get("selected_context") or {}
        return {
            **self._provider_runtime_for_payload(payload).decide_amendment(payload),
            "sidebar_state": self.sidebar_state(selected_context),
        }

    # Legacy artifact helpers remain callable for historical inspection, but
    # no HTTP route or product surface exposes them.
    def unsubscribe_select_current(self, payload: dict) -> dict:
        selected_context = payload.get("selected_context") or {}
        matched = find_matching_item(self._storage_dir, selected_context)
        if matched is None:
            raise ValueError("Selected Gmail message is not in the current local snapshot.")
        item = matched["item"]
        candidate = find_unsubscribe_candidate(
            self._unsubscribe_store.list_candidates(),
            item.get("sender") or selected_context.get("sender") or "",
        )
        if candidate is None:
            raise ValueError("No unsubscribe candidate is available for this email.")
        self._unsubscribe_store.save_selection_states([candidate["list_key"]], [candidate["list_key"]])
        return {
            "acknowledgment": "Saved the historical selection locally. No unsubscribe was executed.",
            "candidate": build_unsubscribe_detail(candidate, self._storage_dir),
            "sidebar_state": self.sidebar_state(selected_context),
        }

    def save_unsubscribe_selections(self, payload: dict, *, analytics_distinct_id: str | None = None) -> dict:
        candidate_keys = payload.get("candidate_keys")
        selected_candidate_keys = payload.get("selected_candidate_keys")
        if not isinstance(candidate_keys, list) or not isinstance(selected_candidate_keys, list):
            raise ValueError("candidate_keys and selected_candidate_keys must be lists.")
        if any(not isinstance(key, str) or not key.strip() for key in candidate_keys):
            raise ValueError("candidate_keys must contain non-empty strings.")
        if any(not isinstance(key, str) or not key.strip() for key in selected_candidate_keys):
            raise ValueError("selected_candidate_keys must contain non-empty strings.")
        candidate_keys = list(dict.fromkeys(key.strip() for key in candidate_keys))
        selected_candidate_keys = list(dict.fromkeys(key.strip() for key in selected_candidate_keys))
        if not set(selected_candidate_keys).issubset(candidate_keys):
            raise ValueError("selected_candidate_keys must be a subset of candidate_keys.")
        known_keys = {candidate.get("list_key") for candidate in self._unsubscribe_store.list_candidates() if candidate.get("list_key")}
        if set(candidate_keys).difference(known_keys):
            raise ValueError("candidate_keys contains an unknown unsubscribe candidate.")
        saved = self._unsubscribe_store.save_selection_states(candidate_keys, selected_candidate_keys)
        selected_count = sum(1 for candidate in saved if candidate.get("decision_state") == "selected")
        return {
            "acknowledgment": f"Saved {selected_count} historical selection{'s' if selected_count != 1 else ''}. Nothing was unsubscribed.",
            "candidate_count": len(saved),
            "selected_count": selected_count,
            "selected_candidate_keys": selected_candidate_keys,
            "gmail_mutation": "none",
            "execution": "none",
        }

    def attention_feedback(self, payload: dict) -> dict:
        feedback = record_attention_feedback(self._storage_dir, payload)
        return {
            "acknowledgment": "Recorded attention feedback. No broader rule was created.",
            "feedback": feedback,
            "gmail_mutation": "none",
            "creates_broader_rule": False,
            "attention_summary": build_daily_attention_summary(self._storage_dir),
        }

    def founder_feedback(self, payload: dict) -> dict:
        feedback = record_founder_feedback(self._storage_dir, payload)
        return {
            "acknowledgment": "Saved feedback locally for later product review.",
            "feedback": feedback,
            "gmail_mutation": "none",
            "external_sync": "none",
        }

    def trigger_gmail_check(self, payload: dict) -> dict:
        if not self._gmail_check_enabled:
            raise ValueError("Gmail checks are disabled for this server.")
        payload = dict(payload)
        payload.setdefault("account_id", infer_gmail_account_id(self._storage_dir))
        runner = self._gmail_run_runner or self._run_daily_gmail_check
        response = trigger_dashboard_gmail_check(self._storage_dir, payload, runner)
        self._runtime_state.invalidate()
        return response

    def check_gmail_coverage(self, payload: dict) -> dict:
        """Read current Gmail Inbox membership without running automation writes."""
        account_id = str(payload.get("account_id") or infer_gmail_account_id(self._storage_dir))
        return self._gmail_coverage_service.check(account_id)

    def check_provider_coverage(self, payload: dict) -> dict:
        """Read current provider Inbox membership without provider mutation."""
        provider = str(payload.get("provider") or "gmail").strip().lower()
        if provider == "gmail":
            return {
                **self.check_gmail_coverage(payload),
                "provider": "gmail",
                "provider_mutation": "none",
            }
        if provider == "protonmail":
            return self._proton_console().check_coverage()
        raise ValueError("Choose Gmail or Proton Mail before checking inbox coverage.")

    def trigger_provider_sync(
        self,
        payload: dict,
        *,
        analytics_distinct_id: str | None = None,
    ) -> dict:
        provider = str(payload.get("provider") or "gmail")
        if provider not in {"gmail", "protonmail"}:
            raise ValueError("Choose Gmail or Proton Mail before syncing.")
        self._capture_workflow_event(
            None,
            "provider sync started",
            {"surface": "gmail_companion", "provider": provider},
            distinct_id=analytics_distinct_id,
        )
        try:
            response = (
                self.trigger_gmail_check(payload)
                if provider == "gmail"
                else self._trigger_proton_sync(payload)
            )
        except Exception as exc:
            self._capture_workflow_event(
                None,
                "provider sync failed",
                {
                    "surface": "gmail_companion",
                    "provider": provider,
                    "error_category": (
                        "invalid_request"
                        if isinstance(exc, (KeyError, ValueError))
                        else "provider_write_error"
                    ),
                },
                distinct_id=analytics_distinct_id,
            )
            raise
        result = response.get("result") or {}
        self._capture_workflow_event(
            None,
            "provider sync completed",
            {
                "surface": "gmail_companion",
                "provider": provider,
                "sync_outcome": str(result.get("outcome") or "completed"),
                "fetched_count_bucket": bucket_count(int(result.get("fetched_count") or 0)),
                "write_failure_count_bucket": bucket_count(int(result.get("write_failure_count") or 0)),
            },
            distinct_id=analytics_distinct_id,
        )
        return response

    def _trigger_proton_sync(self, payload: dict) -> dict:
        if str(payload.get("confirmed") or "").lower() != "true":
            raise ValueError("Confirm the Proton Mail sync before starting it.")
        batch_size = int(payload.get("batch_size") or 25)
        if batch_size < 1 or batch_size > 50:
            raise ValueError("Proton Mail sync batch size must be between 1 and 50.")
        if not self._proton_sync_lock.acquire(blocking=False):
            raise ValueError("A Proton Mail sync is already running.")
        try:
            runner = self._proton_run_runner or self._run_daily_proton_check
            result = runner({
                **payload,
                "provider": "protonmail",
                "account_id": self._proton_account_id,
                "batch_size": batch_size,
            })
        finally:
            self._proton_sync_lock.release()
        if result is None:
            summary = {
                "outcome": "no_new_messages",
                "batch_id": "",
                "fetched_count": 0,
                "auto_applied_count": 0,
                "write_failure_count": 0,
            }
        else:
            summary = {
                "outcome": str(result.get("outcome") or "completed"),
                "batch_id": str(result.get("batch_id") or ""),
                "fetched_count": int(result.get("fetched_count") or 0),
                "reprocessed_count": int(result.get("reprocessed_count") or 0),
                "auto_applied_count": int(result.get("auto_applied_count") or 0),
                "write_failure_count": int(result.get("write_failure_count") or 0),
            }
        return {
            "status": "succeeded",
            "provider": "protonmail",
            "result": summary,
        }

    def preview_attention_rule_proposal(self, payload: dict) -> dict:
        message_id = payload.get("message_id") or ""
        proposal = build_attention_rule_proposal(self._storage_dir, message_id)
        return {
            "proposal": proposal,
            "gmail_mutation": "none",
            "acknowledgment": "Prepared attention rule proposal for review. No broader rule was applied.",
        }

    def review_attention_rule_proposal(self, payload: dict) -> dict:
        proposal_id = payload.get("proposal_id") or ""
        decision = payload.get("decision") or ""
        if decision == "approve":
            proposal = approve_attention_rule_proposal(
                self._storage_dir,
                proposal_id,
                application_mode=payload.get("application_mode") or "future_only",
            )
        elif decision == "reject":
            proposal = reject_attention_rule_proposal(
                self._storage_dir,
                proposal_id,
                notes=payload.get("notes") or "",
            )
        else:
            raise ValueError("Attention rule proposal review requires approve or reject.")
        return {
            "proposal": proposal,
            "gmail_mutation": "none",
        }

    def _run_daily_gmail_check(self, payload: dict):
        account_id = payload.get("account_id") or ""
        if not account_id:
            raise ValueError("No Gmail account id is available for the dashboard run.")
        gmail_client = self._gmail_client_factory(
            account_id,
            self._credentials_dir,
            self._client_secret_path,
            GMAIL_MODIFY_SCOPE,
        )
        return run_daily_gmail_automation(
            account_id=account_id,
            batch_size=payload.get("batch_size") or 50,
            storage_dir=self._storage_dir,
            gmail_client=gmail_client,
            classifier=self._initial_classifier,
            attention_model_client=self._attention_model_client,
        )

    def _run_daily_proton_check(self, payload: dict) -> dict | None:
        proton_client = self._proton_client_factory(
            self._proton_account_id,
            self._proton_credentials_dir,
        )
        return run_live_protonmail_daily_batch(
            account_id=self._proton_account_id,
            batch_size=int(payload.get("batch_size") or 25),
            storage_dir=self._proton_storage_dir,
            protonmail_client=proton_client,
            classifier=self._initial_classifier,
        )








    def render_simulator(self) -> str:
        return render_simulator_html()

    def render_install_page(self, host_header: str) -> str:
        return render_install_page_html(
            origin=server_origin(host_header),
            extension_path=str((Path.cwd() / "extensions" / "gmail_companion").resolve()),
        )

    def render_unsubscribe_review_page(self, query: dict[str, list[str]] | None = None) -> str:
        query = query or {}
        details = [
            build_unsubscribe_detail(candidate, self._storage_dir)
            for candidate in self._unsubscribe_store.list_candidates()
        ]
        return render_unsubscribe_review_page_html(
            details,
            focus_list_key=first_query_value(query, "list_key"),
        )

    def render_daily_dashboard_page(self) -> str:
        return render_daily_dashboard_page_html(
            payload=self._runtime_state.runtime_payload(),
            attention_summary=build_daily_attention_summary(self._storage_dir),
            run_status=load_gmail_dashboard_run_status(self._storage_dir),
            inferred_account_id=infer_gmail_account_id(self._storage_dir),
            gmail_check_enabled=self._gmail_check_enabled,
        )

    def render_panel(self) -> str:
        return render_panel_html()
