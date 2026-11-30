"""
H.Huddair's Nexus-Pulse - Level 2
FastAPI Application Entrypoint & Static GUI Server
Location: Desktop/rabbi/api/app.py
"""

# =====================================================================
# Railway IPv4 Socket Enforcement
# =====================================================================
import socket

if not getattr(socket, "_nexus_ipv4_enforced", False):
    _orig_getaddrinfo = socket.getaddrinfo

    def _ipv4_getaddrinfo(host, port, *args, **kwargs):
        kwargs.pop("family", None)
        rem = list(args)
        if rem:
            rem[0] = socket.AF_INET
            return _orig_getaddrinfo(host, port, *rem, **kwargs)
        return _orig_getaddrinfo(host, port, socket.AF_INET, **kwargs)

    socket.getaddrinfo = _ipv4_getaddrinfo
    socket._nexus_ipv4_enforced = True
# =====================================================================

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional, Dict, Any
from fastapi import FastAPI, HTTPException, Depends, Query, Header, Response, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException

from .routes import router, health_check, get_current_user
from security.machine_fingerprint import generate_machine_fingerprint
from security.license_validator import enforce_security_boundary
from database.db_engine import get_db_engine
from auth.user_manager import get_user_manager
from vault.vault_manager import get_vault_manager

PROJECT_ROOT = Path(__file__).resolve().parent.parent
UI_DIR = PROJECT_ROOT / "ui"

from dotenv import load_dotenv
load_dotenv(PROJECT_ROOT / ".env", override=False)


@asynccontextmanager
async def lifespan(app: FastAPI):
    print("=" * 68)
    print("  H.HUDDAIR'S NEXUS-PULSE [LEVEL 2 ENTERPRISE] - INITIALIZING ENGINE")
    print("=" * 68)
    
    # 0. Strict Production Requirement: Require MONGO_URI from environment
    import os
    mongo_uri = (os.getenv("MONGO_URI") or os.getenv("MONGODB_URI") or "").strip()
    is_test_env = bool(
        os.getenv("PYTEST_CURRENT_TEST") or
        os.getenv("NEXUS_TEST_MODE") or
        os.getenv("TESTING")
    )
    if not mongo_uri and not is_test_env:
        err_msg = (
            "FATAL STARTUP ERROR: 'MONGO_URI' environment variable is missing or empty. "
            "Nexus-Pulse requires a persistent MongoDB connection string (os.getenv('MONGO_URI')) to boot in production. "
            "Local SQLite and ephemeral storage fallbacks are disabled."
        )
        print("=" * 68)
        print(f"  {err_msg}")
        print("=" * 68)
        raise RuntimeError(err_msg)

    # 1. Connect directly to persistent MongoDB
    try:
        from database.mongo_engine import get_mongo_engine
        mongo = get_mongo_engine()
        if mongo and mongo.db is not None:
            safe_target = mongo.uri.split("@")[-1] if mongo.uri and "@" in mongo.uri else "persistent"
            print(f"  MongoDB Engine  : CONNECTED ({safe_target}/{mongo.db.name})")

            # One-time Handover Reset: If handover reset has not yet been executed in live MongoDB Atlas,
            # execute a clean zero-seed wipe of all operational data, test leads, and legacy accounts,
            # ensuring all unique indexes stay intact and the platform starts fresh for Master Admin registration.
            try:
                handover_flag = mongo.db["system_config"].find_one({"key": "handover_reset_v2_completed"})
                if not handover_flag and not is_test_env:
                    from datetime import datetime, timezone
                    print("  Handover Reset  : Performing one-time clean wipe for client handover...")
                    purge_counts = mongo.purge_all(force=True)
                    # Also wipe local SQLite cache
                    with get_db_engine().get_connection() as _sconn:
                        for _tbl in ["users", "vault_leads", "outreach_queue", "inbox_replies", "mailbox_rotator", "suppressed_entities", "dnc_blacklist", "operator_sessions", "service_templates", "dedup_registry"]:
                            try:
                                _sconn.execute(f"DELETE FROM {_tbl};")
                            except Exception:
                                pass
                        _sconn.commit()
                    mongo.db["system_config"].insert_one({
                        "key": "handover_reset_v2_completed",
                        "completed_at": datetime.now(timezone.utc).isoformat(),
                        "purged_records": purge_counts
                    })
                    print("  Handover Reset  : COMPLETED. Zero dummy data in MongoDB Atlas. Ready for fresh Admin registration.")
            except Exception as _h_err:
                print(f"  Handover Reset notice: {_h_err}")

            synced_records = mongo.sync_from_mongo_to_sqlite()
            print(f"  MongoDB Cache   : SYNCED to local SQLite ({synced_records})")
            # Cleanup extra admin accounts (keeps only h.huddair)
            try:
                from auth.user_manager import get_user_manager as _get_um
                _um = _get_um()
                _cleanup = _um.cleanup_extra_admin_accounts()
                if _cleanup.get("cleaned_up"):
                    print(f"  Admin Cleanup   : Removed extra admin accounts: {_cleanup['cleaned_up']}")
                else:
                    print(f"  Admin Cleanup   : Single master admin verified (h.huddair only)")
            except Exception as _ce:
                print(f"  Admin Cleanup notice: {_ce}")
    except Exception as me:
        if not is_test_env:
            raise
        print(f"  MongoDB test notice: {me}")

    # 2. Hardware & Licensing Verification
    try:
        fp = generate_machine_fingerprint()
        hardware_id = fp.get("machine_id", "CLOUD-NODE")
        print(f"  Host Hardware ID: {hardware_id}")
        license_info = enforce_security_boundary(hardware_id)
        print(f"  Security Status : LICENSED (Client: {license_info.get('client_name')}, Tier: {license_info.get('tier')})")
    except Exception as e:
        print(f"  Security / Cloud notice: {e}")

    # 2. Database Schema Initialization & Public Webmail Suppression Clean
    try:
        db = get_db_engine()
        um = get_user_manager()
        purged = db.purge_public_domain_suppressions()
        print(f"  Database Engine : OPERATIONAL ({db.db_path.name})")
        if any(purged.values()):
            print(f"  Suppression Fix : Purged public domain wildcard entries ({purged})")
        if um.has_admin():
            print(f"  User Auth Store : READY (Administrator Initialized)")
        else:
            print(f"  User Auth Store : FRESH (Clean Production State - Awaiting First-Run Admin Setup)")
    except Exception as e:
        print(f"  Database init notice: {e}")

    # 3. Start Background Dispatcher Worker
    dispatcher_task = None
    try:
        from core.outreach.dispatcher_worker import get_dispatcher_worker
        worker = get_dispatcher_worker()
        dispatcher_task = asyncio.create_task(worker.start_background_loop(interval_seconds=30))
        print("  Dispatch Engine : ACTIVE (Background Worker Loop Initialized - 30s cycle)")
    except Exception as e:
        print(f"  Dispatcher startup notice: {e}")

    # 4. Start Automated APScheduler Background Tasks
    apscheduler_mgr = None
    try:
        from core.outreach.apscheduler_manager import get_apscheduler_manager
        apscheduler_mgr = get_apscheduler_manager()
        apscheduler_mgr.start()
        print("  APScheduler     : ACTIVE (Daily send-cap reset, trial checks, bounce feedback)")
    except Exception as e:
        print(f"  APScheduler notice: {e}")

    print("  Nexus-Pulse Level 2 Core Engine ONLINE & READY FOR TRAFFIC")
    print("=" * 68)
    yield
    if dispatcher_task:
        dispatcher_task.cancel()
    if apscheduler_mgr:
        apscheduler_mgr.shutdown()
    print("  Shutting down Nexus-Pulse Level 2 Core Engine...")


def create_app() -> FastAPI:
    app = FastAPI(
        title="H.Huddair's Nexus-Pulse (Level 2 Enterprise)",
        description="Autonomous Multi-Agent B2B Lead Engine with Anti-Theft Hardware Protection & Human Approval Gate",
        version="2.0.0",
        lifespan=lifespan
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["Content-Disposition"]
    )

    # Mount API routes
    app.include_router(router)

    # Global JSON Exception Handlers (ensures API always returns valid JSON, never raw HTML / 502 text)
    @app.exception_handler(StarletteHTTPException)
    async def http_exception_handler(request: Request, exc: StarletteHTTPException):
        return JSONResponse(
            status_code=exc.status_code,
            content={"detail": exc.detail, "status_code": exc.status_code}
        )

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(request: Request, exc: RequestValidationError):
        return JSONResponse(
            status_code=422,
            content={"detail": str(exc), "errors": exc.errors(), "status_code": 422}
        )

    @app.exception_handler(Exception)
    async def generic_exception_handler(request: Request, exc: Exception):
        return JSONResponse(
            status_code=500,
            content={"detail": f"Internal server error: {str(exc)}", "status_code": 500}
        )

    # Mount UI Static directory
    if UI_DIR.exists():
        app.mount("/ui", StaticFiles(directory=str(UI_DIR)), name="ui")

    # Root Health Check telemetry endpoint
    @app.get("/health", tags=["System"])
    def root_health():
        return health_check()

    # PWA Manifest
    @app.get("/manifest.json", tags=["PWA"])
    def serve_manifest():
        manifest_file = UI_DIR / "manifest.json"
        if manifest_file.exists():
            return FileResponse(manifest_file, media_type="application/manifest+json")
        raise HTTPException(status_code=404, detail="Manifest not found")

    # PWA Service Worker (served at root for full / scope)
    @app.get("/sw.js", tags=["PWA"])
    def serve_sw():
        sw_file = UI_DIR / "sw.js"
        if sw_file.exists():
            return FileResponse(
                sw_file,
                media_type="application/javascript",
                headers={
                    "Service-Worker-Allowed": "/",
                    "Cache-Control": "no-cache"
                }
            )
        raise HTTPException(status_code=404, detail="Service worker not found")

    # Favicon
    @app.get("/favicon.ico", tags=["PWA"])
    def serve_favicon():
        fav_file = UI_DIR / "assets" / "favicon.ico"
        if fav_file.exists():
            return FileResponse(fav_file, media_type="image/x-icon")
        return Response(status_code=204)

    # Root file download fallbacks
    @app.get("/backup/download", tags=["Data Export"])
    @app.post("/backup/download", tags=["Data Export"])
    @app.get("/leads/export", tags=["Data Export"])
    @app.post("/leads/export", tags=["Data Export"])
    def root_download_export(format: Optional[str] = "json", current_user: Dict[str, Any] = Depends(get_current_user)):
        from .routes import backup_and_download
        return backup_and_download(format=format, current_user=current_user)

    # Serve main GUI application at root
    @app.get("/")
    def serve_gui():
        index_file = UI_DIR / "index.html"
        if index_file.exists():
            return FileResponse(index_file)
        return {
            "system": "H.Huddair's Nexus-Pulse",
            "tier": "Level-2-Enterprise",
            "status": "ONLINE",
            "api_docs": "/docs"
        }

    return app


app = create_app()
