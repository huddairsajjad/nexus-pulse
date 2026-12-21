"""
Nexus-Pulse Production Build
Database Module: MongoDB Engine & Unique Deduplication Guard
Enforces MongoDB unique indexes on domain and primary_email to prevent duplicate lead insertions.
Provides automatic cloud connection (via MONGO_URI) with transparent mongomock fallback
for offline, local, or containerized environments.
"""

import os
import logging
from datetime import datetime, timezone
from typing import Dict, Any, Optional, List

logger = logging.getLogger("nexus.mongo")

# Try importing pymongo and mongomock
try:
    import pymongo
    import pymongo.errors
except ImportError:
    pymongo = None

try:
    import mongomock
except ImportError:
    mongomock = None


def normalize_workspace_mode(mode: Optional[str]) -> str:
    """Normalizes workspace_mode to 'google', 'bluebook', or 'linkedin' (default 'google')."""
    m = (mode or "google").strip().lower()
    if m in ("bluebook", "thebluebook", "the_bluebook"):
        return "bluebook"
    if m in ("linkedin", "li"):
        return "linkedin"
    return "google"


def build_mode_filter(workspace_mode: Optional[str], allow_shared: bool = False) -> Optional[Dict[str, Any]]:
    """
    Returns a MongoDB filter isolating records to the active workspace_mode.
    Legacy records without workspace_mode belong to 'google'.
    When allow_shared=True (e.g. mailboxes), records marked workspace_mode='all' also match.
    """
    if not workspace_mode:
        return None
    norm = normalize_workspace_mode(workspace_mode)
    if norm == "google":
        clauses: List[Dict[str, Any]] = [
            {"workspace_mode": "google"},
            {"workspace_mode": {"$exists": False}},
            {"workspace_mode": None},
            {"workspace_mode": ""},
        ]
        if allow_shared:
            clauses.append({"workspace_mode": "all"})
        return {"$or": clauses}
    if allow_shared:
        return {"$or": [{"workspace_mode": norm}, {"workspace_mode": "all"}]}
    return {"workspace_mode": norm}


class MongoDatabaseEngine:
    """
    Direct MongoDB persistence engine for Nexus-Pulse Lead persistence and multi-tenant isolation.
    Enforces strict unique indexes on (primary_email, tenant_id) and requires persistent MONGO_URI.
    Collections persist across container restarts. Zero ephemeral or SQLite fallback in production.
    """

    def __init__(self, uri: Optional[str] = None):
        raw_uri = uri or os.environ.get("MONGO_URI") or os.environ.get("MONGODB_URI")
        self.uri = raw_uri.strip() if raw_uri else None
        self.client = None
        self.db = None
        self.is_mock = False
        self._initialize_connection()
        self._ensure_unique_indexes()

    def _initialize_connection(self):
        """
        Connects directly to live MongoDB using MONGO_URI.
        If MONGO_URI is missing or empty, fails fast at startup with a clear error
        instead of silently falling back to local SQLite or ephemeral storage.
        Offline test mode (e.g. pytest) uses mongomock only when explicitly in testing.
        """
        is_test_env = bool(
            os.getenv("PYTEST_CURRENT_TEST") or
            os.getenv("NEXUS_TEST_MODE") or
            os.getenv("TESTING") or
            (self.uri == "mongomock")
        )

        # 1. If explicitly mongomock in test env or running tests without live MONGO_URI:
        if self.uri == "mongomock" or (not self.uri and is_test_env):
            if mongomock:
                self.client = mongomock.MongoClient()
                self.db = self.client["nexus_pulse"]
                self.is_mock = True
                logger.info("[MONGO] Running in isolated test mode with in-memory mongomock.")
                return
            else:
                raise RuntimeError("Test environment requested mock MongoDB but mongomock is not installed.")

        # 2. Production check: MONGO_URI is strictly required!
        if not self.uri:
            err_msg = (
                "FATAL STARTUP ERROR: 'MONGO_URI' environment variable is missing or empty. "
                "Nexus-Pulse requires a persistent MongoDB connection string (os.getenv('MONGO_URI')) to start. "
                "Local SQLite and ephemeral storage fallbacks are disabled in production."
            )
            logger.critical(err_msg)
            raise RuntimeError(err_msg)

        # 3. Direct connection to live MongoDB
        if not pymongo:
            err_msg = "FATAL: 'pymongo' library is not installed. Live MongoDB connection cannot be established."
            logger.critical(err_msg)
            raise RuntimeError(err_msg)

        try:
            self.client = pymongo.MongoClient(
                self.uri,
                serverSelectionTimeoutMS=5000,
                connectTimeoutMS=5000,
                socketTimeoutMS=10000,
                retryWrites=True
            )
            # Test connection with ping
            self.client.admin.command("ping")

            # Determine database name
            try:
                default_db = self.client.get_default_database()
                self.db = default_db if default_db is not None else self.client["nexus_pulse"]
            except Exception:
                db_name = self.uri.split("/")[-1].split("?")[0].strip() or "nexus_pulse"
                self.db = self.client[db_name]

            self.is_mock = False
            safe_target = self.uri.split("@")[-1] if "@" in self.uri else "cluster"
            logger.info(f"[MONGO] Successfully connected directly to live persistent MongoDB ({safe_target}/{self.db.name})")
        except Exception as ex:
            if is_test_env and mongomock:
                logger.warning(f"[MONGO TEST] Live MongoDB unavailable in test suite ({ex}). Using mongomock.")
                self.client = mongomock.MongoClient()
                self.db = self.client["nexus_pulse"]
                self.is_mock = True
                return

            err_msg = (
                f"FATAL STARTUP ERROR: Failed to connect directly to MongoDB via MONGO_URI: {ex}. "
                "Please verify your connection string, credentials, network connectivity, and whitelist settings. "
                "Ephemeral storage fallback is strictly disabled."
            )
            logger.critical(err_msg)
            raise RuntimeError(err_msg) from ex

    def is_live_mongo(self) -> bool:
        """Returns True only when connected to a real persistent MongoDB instance (not mongomock)."""
        return bool(self.db is not None and not self.is_mock)

    def _ensure_connected(self):
        """Validates connection to MongoDB and auto-reconnects if disconnected."""
        if self.client and not self.is_mock and pymongo:
            try:
                self.client.admin.command("ping")
            except Exception:
                logger.warning("[MONGO] Transient connection drop detected; reconnecting...")
                self._initialize_connection()
        elif self.db is None:
            self._initialize_connection()

    def _ensure_unique_indexes(self):
        """
        Enforces indexes on collections including strict tenant_id indexing,
        multi-tenant unique lead index (primary_email, tenant_id),
        and user unique credentials.
        Never drops or wipes collections so data persists across restarts.
        """
        if self.db is None:
            return

        try:
            # 1. Leads collection indexes
            for legacy_idx in ("idx_leads_domain_unique", "idx_leads_email_unique"):
                try:
                    self.db.leads.drop_index(legacy_idx)
                except Exception:
                    pass

            # Multi-tenant unique index: email per tenant_id
            self.db.leads.create_index(
                [("primary_email", pymongo.ASCENDING), ("tenant_id", pymongo.ASCENDING)],
                unique=True,
                name="idx_leads_email_tenant_unique"
            )
            self.db.leads.create_index([("tenant_id", pymongo.ASCENDING)], name="idx_leads_tenant_id")
            self.db.leads.create_index([("operator_id", pymongo.ASCENDING)], name="idx_leads_operator_id")
            self.db.leads.create_index([("owner_username", pymongo.ASCENDING)], name="idx_leads_owner_username")
            self.db.leads.create_index([("domain", pymongo.ASCENDING)], name="idx_leads_domain")
            self.db.leads.create_index([("status", pymongo.ASCENDING)], name="idx_leads_status")
            self.db.leads.create_index([("unsubscribed", pymongo.ASCENDING)], name="idx_leads_unsubscribed")

            # 2. Users collection indexes
            self.db.users.create_index([("username", pymongo.ASCENDING)], unique=True, name="idx_users_username_unique")
            self.db.users.create_index([("email", pymongo.ASCENDING)], unique=True, sparse=True, name="idx_users_email_unique")
            self.db.users.create_index([("id", pymongo.ASCENDING)], unique=True, sparse=True, name="idx_users_id_unique")
            self.db.users.create_index([("tenant_id", pymongo.ASCENDING)], name="idx_users_tenant_id")
            self.db.users.create_index([("role", pymongo.ASCENDING)], name="idx_users_role")

            # 3. Outreach queue collection indexes
            self.db.outreach.create_index([("queue_id", pymongo.ASCENDING)], name="idx_outreach_queue_id")
            self.db.outreach.create_index([("tenant_id", pymongo.ASCENDING)], name="idx_outreach_tenant_id")
            self.db.outreach.create_index([("operator_id", pymongo.ASCENDING)], name="idx_outreach_operator_id")
            self.db.outreach.create_index([("owner_username", pymongo.ASCENDING)], name="idx_outreach_owner_username")
            self.db.outreach.create_index([("status", pymongo.ASCENDING)], name="idx_outreach_status")

            # 4. Mailboxes collection indexes
            self.db.mailboxes.create_index([("mailbox_id", pymongo.ASCENDING)], name="idx_mailboxes_id")
            self.db.mailboxes.create_index([("email_address", pymongo.ASCENDING)], name="idx_mailboxes_email")
            self.db.mailboxes.create_index([("tenant_id", pymongo.ASCENDING)], name="idx_mailboxes_tenant_id")
            self.db.mailboxes.create_index([("operator_id", pymongo.ASCENDING)], name="idx_mailboxes_operator_id")
            self.db.mailboxes.create_index([("owner_username", pymongo.ASCENDING)], name="idx_mailboxes_owner_username")

            # 5. Service Templates, Replies, Blacklist & Logs indexes
            self.db.service_templates.create_index([("tenant_id", pymongo.ASCENDING)], name="idx_templates_tenant_id")
            self.db.service_templates.create_index([("id", pymongo.ASCENDING)], name="idx_templates_id")
            self.db.inbox_replies.create_index([("id", pymongo.ASCENDING)], name="idx_replies_id")
            self.db.inbox_replies.create_index([("lead_id", pymongo.ASCENDING)], name="idx_replies_lead_id")
            self.db.inbox_replies.create_index([("tenant_id", pymongo.ASCENDING)], name="idx_replies_tenant_id")
            self.db.inbox_replies.create_index([("message_id", pymongo.ASCENDING)], name="idx_replies_message_id")
            self.db.blacklist.create_index([("tenant_id", pymongo.ASCENDING)], name="idx_blacklist_tenant_id")
            self.db.suppressed.create_index([("tenant_id", pymongo.ASCENDING)], name="idx_suppressed_tenant_id")
            self.db.logs.create_index([("tenant_id", pymongo.ASCENDING)], name="idx_logs_tenant_id")
            self.db.dedup_registry.create_index([("tenant_id", pymongo.ASCENDING)], name="idx_dedup_tenant_id")

            logger.info("[MONGO] Enforced per-tenant unique indexes and multi-tenant schema isolation.")
        except Exception as ex:
            logger.warning(f"[MONGO] Index setup notice: {ex}")

    def insert_lead(self, lead_dict: Dict[str, Any]) -> Dict[str, Any]:
        """
        Inserts lead into MongoDB collection with strict tenant_id isolation.
        Raises DuplicateKeyError or ValueError if primary_email already exists for this tenant.
        """
        self._ensure_connected()
        if self.db is None:
            return {"success": False, "reason": "NO_MONGO_CONNECTION"}

        clean_doc = dict(lead_dict)
        clean_doc.setdefault("created_at", datetime.now(timezone.utc).isoformat())
        clean_doc.setdefault("unsubscribed", False)
        clean_doc["workspace_mode"] = normalize_workspace_mode(clean_doc.get("workspace_mode"))
        if not clean_doc.get("phone_number"):
            p_list = clean_doc.get("phone_numbers") or []
            clean_doc["phone_number"] = str(p_list[0]).strip() if p_list else (clean_doc.get("phone") or "N/A")
        if not clean_doc.get("website_url") and clean_doc.get("domain"):
            clean_doc["website_url"] = f"https://{str(clean_doc['domain']).strip()}"
        
        # Enforce tenant_id across leads collection
        raw_tenant = clean_doc.get("tenant_id") or clean_doc.get("operator_id") or clean_doc.get("owner_username") or ""
        clean_doc["tenant_id"] = str(raw_tenant).strip()
        clean_doc["owner_username"] = str(clean_doc.get("owner_username") or "").strip().lower()
        if "domain" in clean_doc and clean_doc["domain"]:
            clean_doc["domain"] = clean_doc["domain"].strip().lower()
        if "primary_email" in clean_doc and clean_doc["primary_email"]:
            clean_doc["primary_email"] = clean_doc["primary_email"].strip().lower()

        try:
            res = self.db.leads.insert_one(clean_doc)
            return {
                "success": True,
                "inserted_id": str(res.inserted_id),
                "tenant_id": clean_doc["tenant_id"],
                "domain": clean_doc.get("domain"),
                "primary_email": clean_doc.get("primary_email")
            }
        except pymongo.errors.DuplicateKeyError as dke:
            logger.warning(f"[MONGO DEDUP] Blocked duplicate lead insertion for tenant '{clean_doc['tenant_id']}': {dke}")
            raise ValueError(f"DUPLICATE_LEAD: Lead email already exists in MongoDB for this tenant ({clean_doc.get('primary_email')})")
        except Exception as ex:
            logger.error(f"[MONGO] Lead insert error: {ex}")
            raise

    def is_duplicate(
        self,
        domain: Optional[str] = None,
        email: Optional[str] = None,
        owner_username: Optional[str] = None,
        operator_id: Optional[str] = None,
        tenant_id: Optional[str] = None,
        check_domain: bool = True,
        workspace_mode: Optional[str] = None,
    ) -> bool:
        """Checks if a domain or email already exists in MongoDB leads collection for this tenant and optional workspace_mode."""
        self._ensure_connected()
        if self.db is None:
            return False

        query = []
        if check_domain and domain:
            query.append({"domain": domain.strip().lower()})
        if email:
            query.append({"primary_email": email.strip().lower()})

        if not query:
            return False

        and_parts: List[Dict[str, Any]] = [{"$or": query}]
        tenant_filter = self._build_tenant_filter(owner_username=owner_username, operator_id=operator_id, tenant_id=tenant_id)
        if tenant_filter:
            and_parts.append(tenant_filter)
        if workspace_mode:
            mf = build_mode_filter(workspace_mode, allow_shared=False)
            if mf:
                and_parts.append(mf)
        final_q = {"$and": and_parts} if len(and_parts) > 1 else and_parts[0]
        found = self.db.leads.find_one(final_q)
        return found is not None

    def find_lead(self, query: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Finds single lead matching query."""
        self._ensure_connected()
        if self.db is None:
            return None
        return self.db.leads.find_one(query)

    def set_unsubscribed(self, email_or_domain: str) -> int:
        """Marks lead as unsubscribed: true across MongoDB."""
        self._ensure_connected()
        if self.db is None:
            return 0
        target = email_or_domain.strip().lower()
        res = self.db.leads.update_many(
            {"$or": [{"primary_email": target}, {"domain": target}]},
            {"$set": {"unsubscribed": True, "unsubscribed_at": datetime.now(timezone.utc).isoformat()}}
        )
        return res.modified_count

    def is_unsubscribed(self, email_or_domain: str) -> bool:
        """Checks if lead has unsubscribed: true in MongoDB."""
        self._ensure_connected()
        if self.db is None:
            return False
        target = email_or_domain.strip().lower()
        found = self.db.leads.find_one({
            "$or": [{"primary_email": target}, {"domain": target}],
            "unsubscribed": True
        })
        return found is not None

    @staticmethod
    def build_scope_filter(
        current_user: Optional[Dict[str, Any]] = None,
        operator_id: Optional[str] = None,
        allow_global: bool = False,
        owner_username: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Builds a strict MongoDB query filter for per-user data isolation.

        Admin (h.huddair):
          - If operator_id specified: scopes to that exact operator's records only.
          - Otherwise: scopes ONLY to the admin's own identity fields (u_id, t_id, 'h.huddair',
            'admin'). NEVER includes null/empty-owner records that may belong to deleted operators.

        Operator:
          - Strictly scopes to operator's tenant_id, operator_id, user_id, owner_id, owner_username.
          - Never returns records owned by other operators or the admin.
          - allow_global is now IGNORED — strict isolation always enforced.
        """
        if not current_user:
            op = (operator_id or "").strip()
            own = (owner_username or "").strip().lower()
            if not op and not own:
                return {}
            identities = list({v for v in (op, own) if v})
            clauses: List[Dict[str, Any]] = [
                {"operator_id": {"$in": identities}},
                {"tenant_id": {"$in": identities}},
                {"user_id": {"$in": identities}},
                {"owner_id": {"$in": identities}},
            ]
            if own:
                clauses.append({"owner_username": own})
            return {"$or": clauses}

        role = (current_user.get("role") or "operator").strip().lower()
        u_name = (owner_username or current_user.get("username") or "").strip().lower()
        u_id = str(current_user.get("id") or "").strip()
        t_id = str(current_user.get("tenant_id") or "").strip()
        is_admin = (role == "admin" or u_name in ("admin", "h.huddair"))

        if is_admin:
            if operator_id and operator_id.strip():
                op = operator_id.strip()
                return {
                    "$or": [
                        {"operator_id": op},
                        {"owner_username": op.lower()},
                        {"tenant_id": op},
                        {"user_id": op},
                        {"owner_id": op}
                    ]
                }
            # Admin workspace scope: STRICTLY admin's own identity — no null/orphan leak
            admin_identities = [k for k in [u_id, t_id, u_name, "admin", "h.huddair"] if k]
            admin_names = list({v for v in ["admin", "h.huddair", u_name] if v})
            clauses = [
                {"tenant_id": {"$in": admin_identities}},
                {"operator_id": {"$in": admin_identities}},
                {"owner_username": {"$in": admin_names}},
                {"user_id": {"$in": admin_identities}},
                {"owner_id": {"$in": admin_identities}},
            ]
            return {"$or": clauses}
        else:
            # Strict per-operator isolation — no cross-contamination, no null/orphan records
            if not u_id and not t_id and not u_name:
                # No identity available — return empty set rather than leaking anything
                return {"_id": {"$exists": False}}
            op_identities = list({k for k in [t_id, u_id, u_name] if k})
            clauses = [
                {"tenant_id": {"$in": op_identities}},
                {"operator_id": {"$in": op_identities}},
                {"owner_username": u_name},
                {"user_id": {"$in": op_identities}},
                {"owner_id": {"$in": op_identities}},
            ]
            return {"$or": clauses}

    @staticmethod
    def _build_tenant_filter(
        owner_username: Optional[str] = None,
        operator_id: Optional[str] = None,
        tenant_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Builds a strict MongoDB tenant filter scoped to tenant_id, owner_username and/or operator_id."""
        t_id = (tenant_id or "").strip()
        owner = (owner_username or "").strip().lower()
        op_id = (operator_id or "").strip()

        clauses = []
        if t_id:
            clauses.append({"tenant_id": t_id})
        if op_id and op_id != t_id:
            clauses.append({"operator_id": op_id})
        elif not t_id and op_id:
            clauses.append({"operator_id": op_id})
        if owner and owner != t_id and owner != op_id:
            clauses.append({"owner_username": owner})
        elif not t_id and not op_id and owner:
            clauses.append({"owner_username": owner})

        if not clauses:
            resolved = t_id or op_id or owner
            if resolved:
                return {"$or": [{"tenant_id": resolved}, {"operator_id": resolved}, {"owner_username": resolved.lower()}]}
            return {}
        if len(clauses) == 1:
            return clauses[0]
        return {"$or": clauses}

    def update_outreach_lead_content(
        self,
        queue_id: str,
        lead_id: Optional[str],
        old_email: str,
        new_email: str,
        company_name: str,
        subject: str,
        body: str,
        owner_username: Optional[str] = None,
        operator_id: Optional[str] = None,
        approved_by: Optional[str] = None,
        status: str = "approved",
        tenant_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Persists modified lead/outreach fields in MongoDB (leads & outreach collections),
        strictly scoped to the authenticated user/tenant.
        """
        self._ensure_connected()
        if self.db is None:
            return {"success": False, "reason": "NO_MONGO_CONNECTION"}

        now_iso = datetime.now(timezone.utc).isoformat()
        clean_old = (old_email or "").strip().lower()
        clean_new = (new_email or "").strip().lower()
        owner = (owner_username or "").strip().lower()
        op_id = (operator_id or "").strip()
        t_id = (tenant_id or "").strip() or op_id or owner
        tenant_filter = self._build_tenant_filter(owner_username=owner, operator_id=op_id, tenant_id=t_id)

        identity_clauses: List[Dict[str, Any]] = []
        if lead_id:
            identity_clauses.extend([{"lead_id": lead_id}, {"id": lead_id}])
        elif clean_old:
            identity_clauses.append({"primary_email": clean_old})
        elif clean_new:
            identity_clauses.append({"primary_email": clean_new})

        base_fields: Dict[str, Any] = {
            "company_name": company_name,
            "recipient_email": clean_new,
            "subject": subject,
            "body": body,
            "message_body": body,
            "status": status,
            "updated_at": now_iso,
        }
        if approved_by:
            base_fields["approved_by"] = approved_by
            base_fields["approved_at"] = now_iso
        if owner:
            base_fields["owner_username"] = owner
        if op_id:
            base_fields["operator_id"] = op_id
        if t_id:
            base_fields["tenant_id"] = t_id

        leads_modified = 0
        if identity_clauses:
            lead_filter: Dict[str, Any] = {"$or": identity_clauses} if len(identity_clauses) > 1 else identity_clauses[0]
            if tenant_filter:
                lead_filter = {"$and": [lead_filter, tenant_filter]}
            lead_update = dict(base_fields)
            if clean_new:
                # Only update primary_email if no OTHER lead in this tenant already uses clean_new
                conflict_q: Dict[str, Any] = {"primary_email": clean_new}
                if lead_id:
                    conflict_q["lead_id"] = {"$ne": lead_id}
                if tenant_filter:
                    conflict_q = {"$and": [conflict_q, tenant_filter]}
                if self.db.leads.find_one(conflict_q, {"_id": 1}) is None:
                    lead_update["primary_email"] = clean_new
            try:
                if lead_id:
                    res = self.db.leads.update_one(lead_filter, {"$set": lead_update})
                else:
                    res = self.db.leads.update_many(lead_filter, {"$set": lead_update})
                leads_modified = res.modified_count
            except Exception as ex:
                if pymongo and isinstance(ex, pymongo.errors.DuplicateKeyError):
                    lead_update.pop("primary_email", None)
                    res = self.db.leads.update_one(lead_filter, {"$set": lead_update}) if lead_id else self.db.leads.update_many(lead_filter, {"$set": lead_update})
                    leads_modified = res.modified_count
                else:
                    logger.warning(f"[MONGO] update_outreach_lead_content leads notice: {ex}")

        outreach_doc = dict(base_fields)
        outreach_doc["id"] = queue_id
        outreach_doc["queue_id"] = queue_id
        outreach_doc["status"] = str(status or "approved").upper()
        if lead_id:
            outreach_doc["lead_id"] = lead_id
        if clean_new:
            outreach_doc["primary_email"] = clean_new
            outreach_doc["recipient"] = clean_new
            outreach_doc["recipient_email"] = clean_new
        if t_id:
            outreach_doc["tenant_id"] = t_id
        try:
            existing_out = self.db.outreach.find_one({"$or": [{"id": queue_id}, {"queue_id": queue_id}]})
            if existing_out is not None:
                self.db.outreach.update_one({"_id": existing_out["_id"]}, {"$set": outreach_doc})
            else:
                self.db.outreach.update_one({"id": queue_id}, {"$set": outreach_doc}, upsert=True)
        except Exception as ex:
            logger.warning(f"[MONGO] update_outreach_lead_content outreach notice: {ex}")

        return {"success": True, "leads_modified": leads_modified}

    def claim_outreach_dispatch_lock(
        self,
        queue_id: str,
        owner_username: Optional[str] = None,
        operator_id: Optional[str] = None,
        tenant_id: Optional[str] = None,
        lock_id: str = "",
    ) -> Dict[str, Any]:
        """
        Atomically claims an outreach item for single-send execution in MongoDB.
        Prevents duplicate concurrent dispatches from sending >1 email or double-counting quota.
        """
        self._ensure_connected()
        if self.db is None:
            return {"claimed": True, "no_mongo": True}

        from datetime import timedelta
        now_dt = datetime.now(timezone.utc)
        now_iso = now_dt.isoformat()
        stale_cutoff_iso = (now_dt - timedelta(seconds=90)).isoformat()
        owner = (owner_username or "").strip().lower()
        op_id = (operator_id or "").strip()
        t_id = (tenant_id or "").strip() or op_id or owner
        tenant_filter = self._build_tenant_filter(owner_username=owner, operator_id=op_id, tenant_id=t_id)

        id_filter: Dict[str, Any] = {"$or": [{"id": queue_id}, {"queue_id": queue_id}]}
        if tenant_filter:
            id_filter = {"$and": [id_filter, tenant_filter]}

        claim_query: Dict[str, Any] = {
            "$and": [
                id_filter,
                {
                    "$or": [
                        {"status": {"$in": ["PENDING_APPROVAL", "APPROVED", "SCHEDULED", "FAILED"]}},
                        {"status": "DISPATCHING", "dispatching_at": {"$lt": stale_cutoff_iso}},
                    ]
                },
            ]
        }

        try:
            claimed_doc = self.db.outreach.find_one_and_update(
                claim_query,
                {
                    "$set": {
                        "status": "DISPATCHING",
                        "dispatch_lock_id": lock_id,
                        "dispatching_at": now_iso,
                        "updated_at": now_iso,
                    }
                },
                return_document=pymongo.ReturnDocument.AFTER if pymongo else True,
            )
        except Exception:
            claimed_doc = None

        if claimed_doc:
            d = dict(claimed_doc)
            d.pop("_id", None)
            return {"claimed": True, "doc": d}

        existing = self.db.outreach.find_one(id_filter)
        if not existing:
            return {"claimed": False, "not_found": True}

        cur_status = str(existing.get("status") or "").upper().strip()
        return {"claimed": False, "status": cur_status, "doc": {k: v for k, v in existing.items() if k != "_id"}}

    def release_outreach_dispatch_lock(
        self,
        queue_id: str,
        lock_id: str = "",
        restore_status: str = "APPROVED",
        failure_reason: Optional[str] = None,
        owner_username: Optional[str] = None,
        operator_id: Optional[str] = None,
        tenant_id: Optional[str] = None,
    ) -> None:
        """Releases a dispatch lock back to a clean retryable state (no false increments)."""
        self._ensure_connected()
        if self.db is None:
            return
        now_iso = datetime.now(timezone.utc).isoformat()
        owner = (owner_username or "").strip().lower()
        op_id = (operator_id or "").strip()
        t_id = (tenant_id or "").strip() or op_id or owner
        tenant_filter = self._build_tenant_filter(owner_username=owner, operator_id=op_id, tenant_id=t_id)
        q: Dict[str, Any] = {"$or": [{"id": queue_id}, {"queue_id": queue_id}]}
        if lock_id:
            q = {"$and": [q, {"dispatch_lock_id": lock_id}]}
        if tenant_filter:
            q = {"$and": [q, tenant_filter]}
        set_doc: Dict[str, Any] = {
            "status": restore_status,
            "dispatch_lock_id": None,
            "dispatching_at": None,
            "updated_at": now_iso,
        }
        if failure_reason is not None:
            set_doc["bounce_reason"] = failure_reason
            set_doc["delivery_failure_reason"] = failure_reason
            set_doc["delivery_outcome"] = "failed"
            set_doc["retryable"] = True
        try:
            self.db.outreach.update_one(q, {"$set": set_doc})
        except Exception:
            pass

    def mark_lead_dispatched(
        self,
        queue_id: str,
        lead_id: Optional[str],
        recipient_email: str,
        mailbox_used: str,
        owner_username: Optional[str] = None,
        operator_id: Optional[str] = None,
        delivery_method: str = "WEBHOOK",
        dispatched_at: Optional[str] = None,
        message_id: Optional[str] = None,
        tenant_id: Optional[str] = None,
        subject: Optional[str] = None,
        company_name: Optional[str] = None,
        message_body: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Updates a specific user-owned lead's status to 'dispatched'/'SENT' in MongoDB
        upon verified webhook/SMTP dispatch success, strictly scoped to tenant.
        """
        self._ensure_connected()
        if self.db is None:
            return {"success": False, "reason": "NO_MONGO_CONNECTION"}

        now_iso = dispatched_at or datetime.now(timezone.utc).isoformat()
        clean_email = (recipient_email or "").strip().lower()
        owner = (owner_username or "").strip().lower()
        op_id = (operator_id or "").strip()
        t_id = (tenant_id or "").strip() or op_id or owner
        tenant_filter = self._build_tenant_filter(owner_username=owner, operator_id=op_id, tenant_id=t_id)

        dispatch_fields: Dict[str, Any] = {
            "status": "SENT",
            "delivery_outcome": "confirmed",
            "dispatched_at": now_iso,
            "sent_at": now_iso,
            "scheduled_for": None,
            "bounce_reason": None,
            "bounced_at": None,
            "failed_at": None,
            "delivery_failure_reason": None,
            "is_hot_lead": 0,
            "mailbox_used": mailbox_used,
            "delivery_method": delivery_method,
            "updated_at": now_iso,
        }
        if message_id:
            dispatch_fields["message_id"] = message_id
        if subject is not None:
            dispatch_fields["subject"] = subject
        if company_name is not None:
            dispatch_fields["company_name"] = company_name
        if message_body is not None:
            dispatch_fields["message_body"] = message_body
            dispatch_fields["body"] = message_body
        if t_id:
            dispatch_fields["tenant_id"] = t_id

        identity_clauses: List[Dict[str, Any]] = []
        if lead_id:
            identity_clauses.extend([{"lead_id": lead_id}, {"id": lead_id}])
        elif clean_email:
            identity_clauses.append({"primary_email": clean_email})

        if identity_clauses:
            lead_filter: Dict[str, Any] = {"$or": identity_clauses} if len(identity_clauses) > 1 else identity_clauses[0]
            if tenant_filter:
                lead_filter = {"$and": [lead_filter, tenant_filter]}
            lead_fields = dict(dispatch_fields)
            lead_fields["status"] = "dispatched"
            if clean_email:
                lead_fields["recipient_email"] = clean_email
                conflict_q: Dict[str, Any] = {"primary_email": clean_email}
                if lead_id:
                    conflict_q["lead_id"] = {"$ne": lead_id}
                if tenant_filter:
                    conflict_q = {"$and": [conflict_q, tenant_filter]}
                if self.db.leads.find_one(conflict_q, {"_id": 1}) is None:
                    lead_fields["primary_email"] = clean_email
            try:
                if lead_id:
                    self.db.leads.update_one(lead_filter, {"$set": lead_fields})
                else:
                    self.db.leads.update_many(lead_filter, {"$set": lead_fields})
            except Exception as ex:
                if pymongo and isinstance(ex, pymongo.errors.DuplicateKeyError):
                    lead_fields.pop("primary_email", None)
                    if lead_id:
                        self.db.leads.update_one(lead_filter, {"$set": lead_fields})
                    else:
                        self.db.leads.update_many(lead_filter, {"$set": lead_fields})
                else:
                    logger.warning(f"[MONGO] mark_lead_dispatched leads notice: {ex}")

        outreach_update = dict(dispatch_fields)
        outreach_update["id"] = queue_id
        outreach_update["queue_id"] = queue_id
        outreach_update["status"] = "SENT"
        if lead_id:
            outreach_update["lead_id"] = lead_id
        if clean_email:
            outreach_update["recipient_email"] = clean_email
            outreach_update["primary_email"] = clean_email
            outreach_update["recipient"] = clean_email
        if owner:
            outreach_update["owner_username"] = owner
        if op_id:
            outreach_update["operator_id"] = op_id
        if t_id:
            outreach_update["tenant_id"] = t_id
        try:
            existing_out = self.db.outreach.find_one({"$or": [{"id": queue_id}, {"queue_id": queue_id}]})
            if existing_out is not None:
                self.db.outreach.update_one({"_id": existing_out["_id"]}, {"$set": outreach_update})
            else:
                self.db.outreach.update_one({"id": queue_id}, {"$set": outreach_update}, upsert=True)
        except Exception as ex:
            logger.warning(f"[MONGO] mark_lead_dispatched outreach notice: {ex}")

        return {"success": True, "status": "dispatched"}

    def record_bounce(
        self,
        queue_id: str,
        recipient_email: str,
        bounce_reason: str,
        owner_username: Optional[str] = None,
        operator_id: Optional[str] = None,
        tenant_id: Optional[str] = None,
        lead_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Records recipient bounce outcome in MongoDB outreach and leads."""
        self._ensure_connected()
        if self.db is None:
            return {"success": False, "reason": "NO_MONGO_CONNECTION"}
        now_iso = datetime.now(timezone.utc).isoformat()
        clean_email = (recipient_email or "").strip().lower()
        owner = (owner_username or "").strip().lower()
        op_id = (operator_id or "").strip()
        t_id = (tenant_id or "").strip() or op_id or owner
        tenant_filter = self._build_tenant_filter(owner_username=owner, operator_id=op_id, tenant_id=t_id)

        bounce_fields: Dict[str, Any] = {
            "status": "BOUNCED",
            "delivery_outcome": "bounced",
            "bounced_at": now_iso,
            "bounce_reason": bounce_reason,
            "updated_at": now_iso
        }
        if t_id:
            bounce_fields["tenant_id"] = t_id

        outreach_filter: Dict[str, Any] = {"$or": [{"id": queue_id}, {"queue_id": queue_id}]}
        if tenant_filter:
            outreach_filter = {"$and": [outreach_filter, tenant_filter]}
        try:
            self.db.outreach.update_many(outreach_filter, {"$set": bounce_fields})
            if lead_id:
                l_filter: Dict[str, Any] = {"$or": [{"lead_id": lead_id}, {"id": lead_id}]}
                if tenant_filter:
                    l_filter = {"$and": [l_filter, tenant_filter]}
                self.db.leads.update_one(l_filter, {"$set": bounce_fields})
            elif clean_email:
                l_filter = {"primary_email": clean_email}
                if tenant_filter:
                    l_filter = {"$and": [l_filter, tenant_filter]}
                self.db.leads.update_many(l_filter, {"$set": bounce_fields})
        except Exception as ex:
            logger.warning(f"[MONGO] record_bounce notice: {ex}")

        return {"success": True, "status": "BOUNCED"}

    def record_dispatch_failure(
        self,
        queue_id: str,
        recipient_email: str,
        failure_reason: str,
        owner_username: Optional[str] = None,
        operator_id: Optional[str] = None,
        tenant_id: Optional[str] = None,
        lead_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Records transient/infrastructure dispatch failure (e.g. SMTP timeout) without misclassifying as a recipient bounce."""
        self._ensure_connected()
        if self.db is None:
            return {"success": False, "reason": "NO_MONGO_CONNECTION"}
        now_iso = datetime.now(timezone.utc).isoformat()
        clean_email = (recipient_email or "").strip().lower()
        owner = (owner_username or "").strip().lower()
        op_id = (operator_id or "").strip()
        t_id = (tenant_id or "").strip() or op_id or owner
        tenant_filter = self._build_tenant_filter(owner_username=owner, operator_id=op_id, tenant_id=t_id)

        fail_fields: Dict[str, Any] = {
            "status": "APPROVED",
            "delivery_outcome": "failed",
            "failed_at": now_iso,
            "bounced_at": None,
            "bounce_reason": failure_reason,
            "delivery_failure_reason": failure_reason,
            "updated_at": now_iso,
        }
        if t_id:
            fail_fields["tenant_id"] = t_id

        outreach_filter: Dict[str, Any] = {"$or": [{"id": queue_id}, {"queue_id": queue_id}]}
        if tenant_filter:
            outreach_filter = {"$and": [outreach_filter, tenant_filter]}
        try:
            self.db.outreach.update_many(outreach_filter, {"$set": fail_fields})
            if lead_id:
                l_filter: Dict[str, Any] = {"$or": [{"lead_id": lead_id}, {"id": lead_id}]}
                if tenant_filter:
                    l_filter = {"$and": [l_filter, tenant_filter]}
                self.db.leads.update_one(l_filter, {"$set": {**fail_fields, "status": "approved"}})
            elif clean_email:
                l_filter = {"primary_email": clean_email}
                if tenant_filter:
                    l_filter = {"$and": [l_filter, tenant_filter]}
                self.db.leads.update_many(l_filter, {"$set": {**fail_fields, "status": "approved"}})
        except Exception as ex:
            logger.warning(f"[MONGO] record_dispatch_failure notice: {ex}")

        return {"success": True, "status": "APPROVED"}

    def record_incoming_reply(
        self,
        reply_id: str,
        queue_id: Optional[str],
        lead_id: Optional[str],
        sender_email: str,
        company_name: str,
        subject: str,
        body: str,
        cleaned_body: str,
        snippet: str,
        classification: str,
        is_hot_lead: bool,
        ai_suggested_reply: str = "",
        operator_id: Optional[str] = None,
        owner_username: Optional[str] = None,
        tenant_id: Optional[str] = None,
        message_id: Optional[str] = None,
        workspace_mode: Optional[str] = None,
        received_at: Optional[str] = None,
        mailbox_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Persists incoming reply, hot-lead flags, reply snippet, and updated status
        directly in MongoDB Atlas outreach, leads, and inbox_replies collections.
        Follow-up replies on an active thread update the existing thread doc with the
        latest incoming inquiry text and preserve HOT_LEAD intent unless bounced/unsubscribed.
        """
        self._ensure_connected()
        if self.db is None:
            return {"success": False, "reason": "NO_MONGO_CONNECTION"}

        now_iso = datetime.now(timezone.utc).isoformat()
        eff_received_iso = (received_at or "").strip() or now_iso
        clean_email = (sender_email or "").strip().lower()
        owner = (owner_username or "").strip().lower()
        op_id = (operator_id or "").strip()
        t_id = (tenant_id or "").strip() or op_id or owner
        tenant_filter = self._build_tenant_filter(owner_username=owner, operator_id=op_id, tenant_id=t_id)

        # Check existing reply thread in MongoDB first so follow-ups update the exact thread cleanly
        existing_rep = None
        try:
            rep_lookup_clauses: List[Dict[str, Any]] = [{"id": reply_id}]
            if message_id:
                rep_lookup_clauses.append({"message_id": message_id})
            if lead_id:
                rep_lookup_clauses.append({"lead_id": lead_id})
            elif clean_email:
                rep_lookup_clauses.append({"sender_email": clean_email})
            rep_q: Dict[str, Any] = {"$or": rep_lookup_clauses}
            if tenant_filter:
                rep_q = {"$and": [rep_q, tenant_filter]}
            existing_rep = self.db.inbox_replies.find_one(rep_q)
        except Exception:
            existing_rep = None

        existing_rep_status = str((existing_rep or {}).get("status") or "").upper().strip()
        existing_outreach_status = ""
        inferred_mode = ""
        if queue_id:
            try:
                _oq_st = {"$or": [{"id": queue_id}, {"queue_id": queue_id}]}
                if tenant_filter:
                    _oq_st = {"$and": [_oq_st, tenant_filter]}
                _od = self.db.outreach.find_one(_oq_st, {"status": 1, "workspace_mode": 1})
                if _od:
                    existing_outreach_status = str(_od.get("status") or "").upper().strip()
                    inferred_mode = str(_od.get("workspace_mode") or "").strip()
            except Exception:
                pass
        was_closed = (
            existing_rep_status in ("RESOLVED", "CLOSED", "CONVERTED")
            or existing_outreach_status in ("CLOSED", "CONVERTED", "WON")
        )

        effective_hot = bool(is_hot_lead)
        if was_closed and classification == "NEUTRAL":
            # Pure acknowledgement on an already-Converted/CLOSED thread: log in thread_history without reopening stage
            effective_hot = False
            status_str = "RESOLVED"
            outreach_status_str = "CLOSED"
            lead_status_str = "converted"
        else:
            if not effective_hot and existing_rep and classification not in ("BOUNCE", "BOUNCED", "UNSUBSCRIBE"):
                if existing_rep.get("is_hot_lead") or existing_rep_status == "HOT_LEAD":
                    effective_hot = True
            status_str = "HOT_LEAD" if effective_hot else ("BOUNCED" if classification in ("BOUNCE", "BOUNCED") else ("SUPPRESSED" if classification == "UNSUBSCRIBE" else "REPLIED"))
            outreach_status_str = status_str
            lead_status_str = "hot_lead" if effective_hot else ("bounced" if classification in ("BOUNCE", "BOUNCED") else ("suppressed" if classification == "UNSUBSCRIBE" else "replied"))

        # 1. Update outreach document in MongoDB (strictly scoped by queue_id or lead_id first)
        outreach_update: Dict[str, Any] = {
            "status": outreach_status_str,
            "replied_at": now_iso,
            "reply_snippet": snippet,
            "is_hot_lead": 1 if effective_hot else 0,
            "classification": classification,
            "updated_at": now_iso,
        }
        if queue_id:
            try:
                out_q: Dict[str, Any] = {"$or": [{"id": queue_id}, {"queue_id": queue_id}]}
                if tenant_filter:
                    out_q = {"$and": [out_q, tenant_filter]}
                self.db.outreach.update_one(out_q, {"$set": outreach_update})
            except Exception as ex:
                logger.warning(f"[MONGO] record_incoming_reply outreach notice: {ex}")
        elif lead_id:
            try:
                out_ql: Dict[str, Any] = {"lead_id": lead_id}
                if tenant_filter:
                    out_ql = {"$and": [out_ql, tenant_filter]}
                self.db.outreach.update_one(out_ql, {"$set": outreach_update})
            except Exception as ex:
                logger.warning(f"[MONGO] record_incoming_reply outreach notice: {ex}")
        elif clean_email:
            try:
                out_q2: Dict[str, Any] = {
                    "$or": [
                        {"recipient": clean_email},
                        {"recipient_email": clean_email},
                        {"primary_email": clean_email}
                    ],
                    "status": {"$in": ["SENT", "DISPATCHED", "sent", "dispatched", "REPLIED", "replied", "HOT_LEAD", "hot_lead", "PENDING_APPROVAL", "APPROVED"]}
                }
                if tenant_filter:
                    out_q2 = {"$and": [out_q2, tenant_filter]}
                self.db.outreach.update_one(out_q2, {"$set": outreach_update})
            except Exception as ex:
                logger.warning(f"[MONGO] record_incoming_reply outreach notice: {ex}")

        # 2. Update leads document in MongoDB (strictly scoped by lead_id when known)
        lead_update: Dict[str, Any] = {
            "status": lead_status_str,
            "replied_at": now_iso,
            "reply_snippet": snippet,
            "is_hot_lead": 1 if effective_hot else 0,
            "updated_at": now_iso,
        }
        lead_clauses: List[Dict[str, Any]] = []
        if lead_id:
            lead_clauses.extend([{"lead_id": lead_id}, {"id": lead_id}])
        elif clean_email:
            lead_clauses.append({"primary_email": clean_email})
        if lead_clauses:
            try:
                lead_q: Dict[str, Any] = {"$or": lead_clauses} if len(lead_clauses) > 1 else lead_clauses[0]
                if tenant_filter:
                    lead_q = {"$and": [lead_q, tenant_filter]}
                if lead_id:
                    self.db.leads.update_one(lead_q, {"$set": lead_update})
                else:
                    self.db.leads.update_many(lead_q, {"$set": lead_update})
            except Exception as ex:
                logger.warning(f"[MONGO] record_incoming_reply leads notice: {ex}")

        # 3. Upsert into inbox_replies collection in MongoDB with preserved multi-turn thread_history
        latest_body = cleaned_body or body
        existing_history = list((existing_rep or {}).get("thread_history") or [])
        if existing_rep and not existing_history and (existing_rep.get("cleaned_body") or existing_rep.get("message_body")):
            existing_history.append({
                "direction": "inbound",
                "message_id": existing_rep.get("message_id") or "",
                "subject": existing_rep.get("subject") or subject,
                "body": existing_rep.get("cleaned_body") or existing_rep.get("message_body") or "",
                "classification": existing_rep.get("classification") or "INTERESTED",
                "timestamp": existing_rep.get("received_at") or now_iso,
            })
        seen_turn_ids = {t.get("message_id") for t in existing_history if t.get("message_id")}
        is_duplicate_turn = bool(
            (message_id and message_id in seen_turn_ids)
            or (not message_id and existing_history and existing_history[-1].get("body") == latest_body and existing_history[-1].get("direction") == "inbound")
        )
        if not is_duplicate_turn:
            existing_history.append({
                "direction": "inbound",
                "message_id": message_id or "",
                "subject": subject,
                "body": latest_body,
                "classification": classification,
                "timestamp": eff_received_iso,
            })

        eff_mode = normalize_workspace_mode(workspace_mode or inferred_mode or (existing_rep or {}).get("workspace_mode"))
        reply_doc: Dict[str, Any] = {
            "id": (existing_rep or {}).get("id") or reply_id,
            "lead_id": lead_id or (existing_rep or {}).get("lead_id") or "",
            "queue_id": queue_id or (existing_rep or {}).get("queue_id") or "",
            "sender_email": clean_email,
            "company_name": company_name,
            "subject": subject,
            "message_body": latest_body,
            "cleaned_body": cleaned_body,
            "reply_snippet": snippet,
            "classification": classification,
            "is_hot_lead": 1 if effective_hot else 0,
            "status": status_str,
            "received_at": eff_received_iso,
            "operator_id": op_id,
            "owner_username": owner,
            "tenant_id": t_id,
            "workspace_mode": eff_mode,
            "updated_at": now_iso,
            "thread_history": existing_history,
        }
        if mailbox_id:
            reply_doc["mailbox_id"] = str(mailbox_id).strip()
        elif existing_rep and existing_rep.get("mailbox_id"):
            reply_doc["mailbox_id"] = existing_rep["mailbox_id"]
        if ai_suggested_reply:
            reply_doc["ai_suggested_reply"] = ai_suggested_reply
        elif existing_rep and existing_rep.get("ai_suggested_reply"):
            reply_doc["ai_suggested_reply"] = existing_rep["ai_suggested_reply"]
        else:
            reply_doc["ai_suggested_reply"] = ""
        if message_id:
            reply_doc["message_id"] = message_id

        try:
            if existing_rep is not None:
                self.db.inbox_replies.update_one({"_id": existing_rep["_id"]}, {"$set": reply_doc})
            else:
                rep_filter: Dict[str, Any] = {"id": reply_doc["id"]}
                self.db.inbox_replies.update_one(rep_filter, {"$set": reply_doc}, upsert=True)
        except Exception as ex:
            logger.warning(f"[MONGO] record_incoming_reply inbox_replies notice: {ex}")

        return {"success": True, "reply_id": reply_doc["id"], "status": status_str, "thread_history": existing_history}

    def record_outbound_thread_reply(
        self,
        reply_id: Optional[str],
        queue_id: Optional[str],
        lead_id: Optional[str],
        recipient_email: str,
        subject: str,
        response_body: str,
        owner_username: Optional[str] = None,
        operator_id: Optional[str] = None,
        tenant_id: Optional[str] = None,
        dispatched_via: str = "WEBHOOK",
        sender_email: str = "",
    ) -> Dict[str, Any]:
        """Appends outbound hot-reply turn to thread_history and marks ONLY the specific lead/queue/reply Converted."""
        self._ensure_connected()
        if self.db is None:
            return {"success": False, "reason": "NO_MONGO_CONNECTION"}
        now_iso = datetime.now(timezone.utc).isoformat()
        clean_email = (recipient_email or "").strip().lower()
        owner = (owner_username or "").strip().lower()
        op_id = (operator_id or "").strip()
        t_id = (tenant_id or "").strip() or op_id or owner
        tf = self._build_tenant_filter(owner_username=owner, operator_id=op_id, tenant_id=t_id)

        rep_or: List[Dict[str, Any]] = []
        if reply_id:
            rep_or.extend([{"id": reply_id}, {"reply_id": reply_id}])
        if lead_id:
            rep_or.append({"lead_id": lead_id})
        if queue_id:
            rep_or.append({"queue_id": queue_id})
        if not rep_or and clean_email:
            rep_or.append({"sender_email": clean_email})

        if rep_or:
            rep_q: Dict[str, Any] = {"$or": rep_or} if len(rep_or) > 1 else rep_or[0]
            if tf:
                rep_q = {"$and": [rep_q, tf]}
            existing_rep = self.db.inbox_replies.find_one(rep_q)
            if existing_rep:
                hist = list(existing_rep.get("thread_history") or [])
                hist.append({
                    "direction": "outbound",
                    "subject": subject,
                    "body": response_body,
                    "sender_email": sender_email,
                    "delivery_method": dispatched_via,
                    "timestamp": now_iso,
                })
                self.db.inbox_replies.update_one(
                    {"_id": existing_rep["_id"]},
                    {"$set": {
                        "status": "RESOLVED",
                        "is_hot_lead": 0,
                        "resolved_at": now_iso,
                        "updated_at": now_iso,
                        "thread_history": hist,
                    }}
                )

        out_or: List[Dict[str, Any]] = []
        if queue_id:
            out_or.extend([{"id": queue_id}, {"queue_id": queue_id}])
        if lead_id:
            out_or.append({"lead_id": lead_id})
        if not out_or and reply_id:
            out_or.extend([{"id": reply_id}, {"queue_id": reply_id}])
        if not out_or and clean_email:
            out_or.extend([{"recipient": clean_email}, {"recipient_email": clean_email}, {"primary_email": clean_email}])
        if out_or:
            out_q: Dict[str, Any] = {"$or": out_or} if len(out_or) > 1 else out_or[0]
            if tf:
                out_q = {"$and": [out_q, tf]}
            self.db.outreach.update_one(
                out_q,
                {"$set": {
                    "status": "CLOSED",
                    "is_hot_lead": 0,
                    "converted_at": now_iso,
                    "replied_at": now_iso,
                    "updated_at": now_iso,
                    "last_outbound_reply": response_body,
                    "last_outbound_via": dispatched_via,
                }}
            )

        lead_or: List[Dict[str, Any]] = []
        if lead_id:
            lead_or.extend([{"lead_id": lead_id}, {"id": lead_id}])
        elif clean_email:
            lead_or.append({"primary_email": clean_email})
        if lead_or:
            lead_q: Dict[str, Any] = {"$or": lead_or} if len(lead_or) > 1 else lead_or[0]
            if tf:
                lead_q = {"$and": [lead_q, tf]}
            self.db.leads.update_one(
                lead_q,
                {"$set": {"status": "converted", "is_hot_lead": 0, "converted_at": now_iso, "updated_at": now_iso}}
            )

        return {"success": True, "status": "RESOLVED", "stage": "Converted"}

    def find_hot_leads(
        self,
        operator_id: Optional[str] = None,
        owner_username: Optional[str] = None,
        tenant_id: Optional[str] = None,
        is_admin: bool = False,
        workspace_mode: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Queries active hot leads from MongoDB inbox_replies collection, strictly scoped per user/admin."""
        self._ensure_connected()
        if self.db is None:
            return []
        owner = (owner_username or "").strip().lower()
        op_id = (operator_id or "").strip()
        t_id = (tenant_id or "").strip() or op_id or owner

        q: Dict[str, Any] = {
            "$and": [
                {
                    "$or": [
                        {"is_hot_lead": 1},
                        {"is_hot_lead": True},
                        {"classification": {"$in": ["INTERESTED", "HOT_LEAD"]}},
                        {"status": {"$in": ["HOT_LEAD", "hot_lead"]}},
                    ]
                },
                {"status": {"$nin": ["RESOLVED", "resolved", "CLOSED", "closed", "CONVERTED", "converted"]}},
            ]
        }
        if is_admin:
            admin_identities = [k for k in ["admin", "h.huddair", owner, op_id, t_id] if k]
            admin_filter = {
                "$or": [
                    {"owner_username": {"$in": admin_identities}},
                    {"operator_id": {"$in": admin_identities}},
                    {"tenant_id": {"$in": admin_identities}},
                ]
            }
            q = {"$and": [q, admin_filter]}
        else:
            tenant_filter = self._build_tenant_filter(owner_username=owner, operator_id=op_id, tenant_id=t_id)
            if tenant_filter:
                q = {"$and": [q, tenant_filter]}

        mf = build_mode_filter(workspace_mode)
        if mf:
            q = {"$and": [q, mf]}

        try:
            cursor = self.db.inbox_replies.find(q).sort("received_at", -1)
            results = []
            for doc in cursor:
                d = dict(doc)
                d.pop("_id", None)
                results.append(d)
            return results
        except Exception as ex:
            logger.warning(f"[MONGO] find_hot_leads error: {ex}")
            return []

    def find_all_replies(
        self,
        operator_id: Optional[str] = None,
        owner_username: Optional[str] = None,
        tenant_id: Optional[str] = None,
        is_admin: bool = False,
        workspace_mode: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Queries all logged replies from MongoDB inbox_replies collection, strictly scoped per user/admin."""
        self._ensure_connected()
        if self.db is None:
            return []
        owner = (owner_username or "").strip().lower()
        op_id = (operator_id or "").strip()
        t_id = (tenant_id or "").strip() or op_id or owner

        q: Dict[str, Any] = {}
        if is_admin:
            admin_identities = [k for k in ["admin", "h.huddair", owner, op_id, t_id] if k]
            q = {
                "$or": [
                    {"owner_username": {"$in": admin_identities}},
                    {"operator_id": {"$in": admin_identities}},
                    {"tenant_id": {"$in": admin_identities}},
                ]
            }
        else:
            tenant_filter = self._build_tenant_filter(owner_username=owner, operator_id=op_id, tenant_id=t_id)
            if tenant_filter:
                q = tenant_filter

        mf = build_mode_filter(workspace_mode)
        if mf:
            q = {"$and": [q, mf]} if q else mf

        try:
            cursor = self.db.inbox_replies.find(q).sort("received_at", -1)
            results = []
            for doc in cursor:
                d = dict(doc)
                d.pop("_id", None)
                results.append(d)
            return results
        except Exception as ex:
            logger.warning(f"[MONGO] find_all_replies error: {ex}")
            return []

    def increment_mailbox_sent_today(
        self,
        mailbox_id: Optional[str],
        email_address: str,
        owner_username: Optional[str] = None,
        operator_id: Optional[str] = None,
        sent_today: Optional[int] = None,
        daily_limit: Optional[int] = None,
        tenant_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Increments or syncs only the active user's mailbox daily sent counter (sent_today) in MongoDB.
        Strictly scoped to tenant_id.
        """
        self._ensure_connected()
        if self.db is None:
            return {"success": False, "reason": "NO_MONGO_CONNECTION"}

        now_iso = datetime.now(timezone.utc).isoformat()
        today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        clean_email = (email_address or "").strip().lower()
        owner = (owner_username or "").strip().lower()
        op_id = (operator_id or "").strip()
        t_id = (tenant_id or "").strip() or op_id or owner
        tenant_filter = self._build_tenant_filter(owner_username=owner, operator_id=op_id, tenant_id=t_id)

        mb_clauses: List[Dict[str, Any]] = []
        if mailbox_id:
            mb_clauses.append({"mailbox_id": mailbox_id})
            mb_clauses.append({"id": mailbox_id})
        if clean_email:
            mb_clauses.append({"email_address": clean_email})
        if not mb_clauses:
            return {"success": False, "reason": "MISSING_MAILBOX_KEY"}

        mb_filter: Dict[str, Any] = {"$or": mb_clauses} if len(mb_clauses) > 1 else mb_clauses[0]
        if tenant_filter:
            mb_filter = {"$and": [mb_filter, tenant_filter]}

        set_fields: Dict[str, Any] = {
            "email_address": clean_email,
            "last_reset_date": today_str,
            "last_sent_at": now_iso,
            "updated_at": now_iso,
        }
        if mailbox_id:
            set_fields["mailbox_id"] = mailbox_id
        if owner:
            set_fields["owner_username"] = owner
        if op_id:
            set_fields["operator_id"] = op_id
        if t_id:
            set_fields["tenant_id"] = t_id
        if daily_limit is not None:
            set_fields["daily_limit"] = int(daily_limit)

        try:
            existing_mb = self.db.mailboxes.find_one(mb_filter)
            if sent_today is not None:
                set_fields["sent_today"] = int(sent_today)
                self.db.mailboxes.update_one(mb_filter, {"$set": set_fields}, upsert=True)
                new_val = int(sent_today)
            elif existing_mb and str(existing_mb.get("last_reset_date") or "") != today_str:
                set_fields["sent_today"] = 1
                self.db.mailboxes.update_one(mb_filter, {"$set": set_fields}, upsert=True)
                new_val = 1
            else:
                self.db.mailboxes.update_one(mb_filter, {"$set": set_fields, "$inc": {"sent_today": 1}}, upsert=True)
                new_val = int((existing_mb or {}).get("sent_today", 0)) + 1
        except Exception as ex:
            logger.warning(f"[MONGO] increment_mailbox_sent_today notice: {ex}")
            return {"success": False, "error": str(ex)}

        return {"success": True, "sent_today": new_val}

    def find_user(self, query: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Finds a single user document in MongoDB."""
        self._ensure_connected()
        if self.db is None:
            return None
        doc = self.db.users.find_one(query)
        if doc:
            doc = dict(doc)
            doc.pop("_id", None)
            return doc
        return None

    def upsert_user(self, user_doc: Dict[str, Any]) -> bool:
        """Upserts a user document into MongoDB users collection."""
        self._ensure_connected()
        if self.db is None:
            return False
        clean = dict(user_doc)
        clean.pop("_id", None)
        username = clean.get("username", "").strip().lower()
        if not username:
            return False
        clean["username"] = username
        if not clean.get("tenant_id"):
            clean["tenant_id"] = clean.get("id") or username
        self.db.users.update_one({"username": username}, {"$set": clean}, upsert=True)
        return True

    def count_users(self, query: Optional[Dict[str, Any]] = None) -> int:
        """Counts user documents in MongoDB."""
        self._ensure_connected()
        if self.db is None:
            return 0
        return self.db.users.count_documents(query or {})

    def has_admin(self) -> bool:
        """Checks if an administrator exists in MongoDB users collection."""
        return self.count_users({"role": "admin"}) > 0

    def list_users(self, tenant_id: Optional[str] = None, role: Optional[str] = None) -> List[Dict[str, Any]]:
        """Lists users with optional tenant_id and role filtering."""
        self._ensure_connected()
        if self.db is None:
            return []
        q: Dict[str, Any] = {}
        if tenant_id:
            q["tenant_id"] = str(tenant_id).strip()
        if role:
            q["role"] = role
        cursor = self.db.users.find(q)
        results = []
        for doc in cursor:
            d = dict(doc)
            d.pop("_id", None)
            results.append(d)
        return results

    def update_user(self, username_or_id: str, updates: Dict[str, Any]) -> bool:
        """Updates fields on an existing user in MongoDB."""
        self._ensure_connected()
        if self.db is None:
            return False
        clean = dict(updates)
        clean.pop("_id", None)
        target = username_or_id.strip()
        res = self.db.users.update_many(
            {"$or": [{"username": target.lower()}, {"id": target}]},
            {"$set": clean}
        )
        return res.modified_count > 0

    def delete_user(self, user_id_or_username: str) -> bool:
        """Deletes a user from MongoDB."""
        self._ensure_connected()
        if self.db is None:
            return False
        target = user_id_or_username.strip()
        res = self.db.users.delete_many({"$or": [{"username": target.lower()}, {"id": target}]})
        return res.deleted_count > 0

    def find_leads(
        self,
        tenant_id: Optional[str] = None,
        owner_username: Optional[str] = None,
        operator_id: Optional[str] = None,
        query: Optional[Dict[str, Any]] = None,
        limit: int = 100,
        skip: int = 0
    ) -> List[Dict[str, Any]]:
        """Finds leads strictly scoped to the tenant."""
        self._ensure_connected()
        if self.db is None:
            return []
        tenant_filter = self._build_tenant_filter(owner_username=owner_username, operator_id=operator_id, tenant_id=tenant_id)
        final_query = dict(query or {})
        if tenant_filter:
            final_query = {"$and": [final_query, tenant_filter]} if final_query else tenant_filter
        cursor = self.db.leads.find(final_query).skip(skip).limit(limit)
        results = []
        for doc in cursor:
            d = dict(doc)
            d.pop("_id", None)
            results.append(d)
        return results

    def count_leads(
        self,
        tenant_id: Optional[str] = None,
        owner_username: Optional[str] = None,
        operator_id: Optional[str] = None,
        query: Optional[Dict[str, Any]] = None
    ) -> int:
        """Counts leads strictly scoped to the tenant."""
        self._ensure_connected()
        if self.db is None:
            return 0
        tenant_filter = self._build_tenant_filter(owner_username=owner_username, operator_id=operator_id, tenant_id=tenant_id)
        final_query = dict(query or {})
        if tenant_filter:
            final_query = {"$and": [final_query, tenant_filter]} if final_query else tenant_filter
        return self.db.leads.count_documents(final_query)

    def log_audit_event(
        self,
        action: str,
        operator_id: Optional[str] = None,
        owner_username: Optional[str] = None,
        detail: Optional[str] = None,
        device_id: Optional[str] = None,
        tenant_id: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """Records an immutable audit event in the MongoDB logs collection."""
        self._ensure_connected()
        if self.db is None:
            return False
        now_iso = datetime.now(timezone.utc).isoformat()
        log_doc = {
            "action": str(action).upper(),
            "operator_id": str(operator_id or "").strip(),
            "owner_username": str(owner_username or "").strip().lower(),
            "tenant_id": str(tenant_id or operator_id or "").strip(),
            "detail": str(detail or ""),
            "device_id": str(device_id or ""),
            "timestamp": now_iso,
            "created_at": now_iso,
        }
        if metadata:
            log_doc["metadata"] = metadata
        try:
            self.db.logs.insert_one(log_doc)
            return True
        except Exception as ex:
            logger.warning(f"[MONGO] log_audit_event error: {ex}")
            return False

    def get_operator_daily_sends(
        self,
        operator_id: Optional[str] = None,
        owner_username: Optional[str] = None,
        tenant_id: Optional[str] = None,
    ) -> int:
        """
        Calculates real confirmed dispatches sent today (UTC) for this operator/tenant from MongoDB outreach.
        """
        self._ensure_connected()
        if self.db is None:
            return 0
        today_prefix = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        tenant_filter = self._build_tenant_filter(owner_username=owner_username, operator_id=operator_id, tenant_id=tenant_id)
        status_clause = {
            "$or": [
                {"status": {"$in": ["SENT", "DELIVERED", "sent", "delivered", "dispatched", "DISPATCHED", "REPLIED", "replied", "HOT_LEAD", "hot_lead"]}},
                {"sent_at": {"$regex": f"^{today_prefix}"}},
                {"dispatched_at": {"$regex": f"^{today_prefix}"}},
            ]
        }
        date_clause = {
            "$or": [
                {"sent_at": {"$regex": f"^{today_prefix}"}},
                {"dispatched_at": {"$regex": f"^{today_prefix}"}},
                {"updated_at": {"$regex": f"^{today_prefix}"}},
            ]
        }
        query: Dict[str, Any] = {"$and": [status_clause, date_clause]}
        if tenant_filter:
            query = {"$and": [query, tenant_filter]}
        try:
            return self.db.outreach.count_documents(query)
        except Exception as ex:
            logger.warning(f"[MONGO] get_operator_daily_sends count notice: {ex}")
            return 0

    def check_operator_dispatch_quota(
        self,
        operator_id: str,
        owner_username: Optional[str] = None,
        tenant_id: Optional[str] = None,
        requested_count: int = 1,
    ) -> Dict[str, Any]:
        """
        Enforces active status, subscription expiry, and daily Send quota in MongoDB.
        Returns: {"allowed": bool, "allowed_count": int, "daily_quota": int, "sent_today": int, "remaining_quota": int, "reason": str}
        """
        self._ensure_connected()
        if self.db is None:
            return {"allowed": True, "allowed_count": requested_count, "daily_quota": 50, "sent_today": 0, "remaining_quota": requested_count, "reason": "NO_MONGO_FALLBACK"}

        clean_op = (operator_id or "").strip()
        clean_owner = (owner_username or "").strip().lower()

        # 1. Fetch user doc from MongoDB
        user_doc = None
        if clean_op:
            user_doc = self.find_user({"id": clean_op}) or self.find_user({"username": clean_op.lower()})
        if not user_doc and clean_owner:
            user_doc = self.find_user({"username": clean_owner})

        if not user_doc:
            return {"allowed": True, "allowed_count": requested_count, "daily_quota": 50, "sent_today": 0, "remaining_quota": 50, "reason": "OK"}

        role = user_doc.get("role", "operator")
        is_admin = (role == "admin")

        # 2. Check active status
        if int(user_doc.get("is_active", 1)) != 1:
            return {
                "allowed": False,
                "allowed_count": 0,
                "daily_quota": 0,
                "sent_today": 0,
                "remaining_quota": 0,
                "reason": "ACCOUNT_REVOKED: Your operator account access has been revoked."
            }

        # 3. Check subscription / trial expiry
        now_utc = datetime.now(timezone.utc)
        if not is_admin:
            exp_str = user_doc.get("expiry_date")
            if exp_str:
                try:
                    exp_dt = datetime.fromisoformat(str(exp_str).replace(" ", "T"))
                    if exp_dt.tzinfo is None:
                        exp_dt = exp_dt.replace(tzinfo=timezone.utc)
                    if now_utc > exp_dt:
                        return {
                            "allowed": False,
                            "allowed_count": 0,
                            "daily_quota": 0,
                            "sent_today": 0,
                            "remaining_quota": 0,
                            "reason": f"ACCOUNT_EXPIRED: Your operator account subscription expired on {exp_str.split(' ')[0]}."
                        }
                except Exception:
                    pass

            sub_exp = user_doc.get("subscription_expires_at")
            if sub_exp and user_doc.get("subscription_status") == "active":
                try:
                    s_dt = datetime.fromisoformat(str(sub_exp).replace(" ", "T"))
                    if s_dt.tzinfo is None:
                        s_dt = s_dt.replace(tzinfo=timezone.utc)
                    if now_utc > s_dt:
                        return {
                            "allowed": False,
                            "allowed_count": 0,
                            "daily_quota": 0,
                            "sent_today": 0,
                            "remaining_quota": 0,
                            "reason": f"SUBSCRIPTION_EXPIRED: Your active plan expired on {str(sub_exp).split(' ')[0]}."
                        }
                except Exception:
                    pass

        # 4. Check Unified Daily Send Quota (global across google, bluebook, linkedin)
        daily_send_quota = int(user_doc.get("daily_send_quota", 1000 if is_admin else 50))
        today_str = now_utc.strftime("%Y-%m-%d")
        stored_sends = int(user_doc.get("daily_sends_today") or 0) if str(user_doc.get("usage_reset_date") or "") == today_str else 0
        outreach_sends = self.get_operator_daily_sends(operator_id=clean_op, owner_username=clean_owner, tenant_id=tenant_id)
        sent_today = max(stored_sends, outreach_sends)
        remaining = max(0, daily_send_quota - sent_today)

        if remaining <= 0:
            return {
                "allowed": False,
                "allowed_count": 0,
                "daily_quota": daily_send_quota,
                "sent_today": sent_today,
                "remaining_quota": 0,
                "reason": f"DAILY_SEND_QUOTA_REACHED: Daily limit of {daily_send_quota} emails reached for today. Reset at 00:00 UTC."
            }

        allowed_count = min(requested_count, remaining)
        return {
            "allowed": True,
            "allowed_count": allowed_count,
            "daily_quota": daily_send_quota,
            "sent_today": sent_today,
            "remaining_quota": remaining,
            "reason": "OK"
        }

    def reset_user_device_lock(self, user_id_or_username: str) -> bool:
        """Clears bound device_lock_id in MongoDB users collection so operator can bind a new laptop on next login."""
        self._ensure_connected()
        if self.db is None:
            return False
        target = user_id_or_username.strip()
        res = self.db.users.update_many(
            {"$or": [{"username": target.lower()}, {"id": target}]},
            {"$set": {"device_lock_id": None, "device_lock_reset_at": datetime.now(timezone.utc).isoformat()}}
        )
        return res.modified_count > 0

    def sync_from_mongo_to_sqlite(self) -> Dict[str, int]:
        """
        Synchronizes all persistent data from MongoDB Atlas collections
        (users, mailboxes, service_templates, outreach, leads) into local SQLite.
        Never drops or wipes collections so existing records in MongoDB Atlas
        are immediately visible across Railway container restarts and redeployments.
        """
        self._ensure_connected()
        synced_counts = {"users": 0, "mailboxes": 0, "service_templates": 0, "outreach": 0, "leads": 0}
        if self.db is None:
            return synced_counts

        try:
            from database.db_engine import get_db_engine
            db = get_db_engine()
        except Exception as e:
            logger.warning(f"[MONGO SYNC] Could not load db_engine: {e}")
            return synced_counts

        with db.get_connection() as conn:
            # 1. Sync users
            try:
                user_docs = list(self.db.users.find({}))
                for u in user_docs:
                    u_id = u.get("id") or str(u.get("_id"))
                    u_tenant = u.get("tenant_id") or u_id
                    u_user = (u.get("username") or "").strip().lower()
                    if not u_user:
                        continue
                    u_pass = u.get("password_hash") or ""
                    u_role = u.get("role", "operator")
                    u_name = u.get("full_name", u_user)
                    u_email = u.get("email", f"{u_user}@nexus-pulse.io")
                    u_act = int(u.get("is_active", 1))
                    u_dev = u.get("device_lock_id")
                    u_dev_en = int(u.get("device_lock_enabled", 1))
                    u_exp = u.get("expiry_date", "2099-12-31 23:59:59")
                    u_scrape = int(u.get("daily_scrape_quota", 5000 if u_role == "admin" else 200))
                    u_send = int(u.get("daily_send_quota", 1000 if u_role == "admin" else 50))
                    u_lic = u.get("license_key", "")
                    u_trial = u.get("trial_status", "active")
                    u_sub = u.get("subscription_status", "none")

                    conn.execute("""
                        INSERT OR REPLACE INTO users (
                            id, tenant_id, username, password_hash, role, full_name, email,
                            is_active, device_lock_id, device_lock_enabled, expiry_date,
                            daily_scrape_quota, daily_send_quota, license_key, trial_status, subscription_status
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, (u_id, u_tenant, u_user, u_pass, u_role, u_name, u_email, u_act, u_dev, u_dev_en, u_exp, u_scrape, u_send, u_lic, u_trial, u_sub))
                    synced_counts["users"] += 1
            except Exception as ex:
                logger.warning(f"[MONGO SYNC] Error syncing users: {ex}")

            # 2. Sync mailboxes
            try:
                today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
                mb_docs = list(self.db.mailboxes.find({}))
                for mb in mb_docs:
                    mb_id = mb.get("id") or mb.get("mailbox_id") or str(mb.get("_id"))
                    mb_email = (mb.get("email_address") or "").strip().lower()
                    if not mb_email:
                        continue
                    mb_name = mb.get("display_name", mb_email.split("@")[0])
                    mb_dom = mb.get("domain") or mb_email.split("@")[-1]
                    mb_limit = int(mb.get("daily_limit", 45))
                    mb_sent = int(mb.get("sent_today", 0))
                    mb_reset = mb.get("last_reset_date", today_str)
                    mb_act = int(mb.get("is_active", 1))
                    mb_op = mb.get("operator_id") or ""
                    mb_owner = (mb.get("owner_username") or "").strip().lower()
                    mb_tenant = mb.get("tenant_id") or mb_op or mb_owner
                    mb_shost = mb.get("smtp_host", "")
                    mb_sport = int(mb.get("smtp_port", 587))
                    mb_suser = mb.get("smtp_username", "")
                    mb_spass = mb.get("smtp_password", "")
                    mb_ihost = mb.get("imap_host", "")
                    mb_iport = int(mb.get("imap_port", 993))
                    mb_iuser = mb.get("imap_username", "")
                    mb_ipass = mb.get("imap_password", "")
                    mb_hook = mb.get("webhook_url", "")

                    conn.execute("""
                        INSERT OR REPLACE INTO mailbox_rotator (
                            id, email_address, display_name, domain, daily_limit, sent_today,
                            last_reset_date, is_active, operator_id, owner_username, tenant_id,
                            smtp_host, smtp_port, smtp_username, smtp_password,
                            imap_host, imap_port, imap_username, imap_password, webhook_url
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, (mb_id, mb_email, mb_name, mb_dom, mb_limit, mb_sent, mb_reset, mb_act, mb_op, mb_owner, mb_tenant,
                          mb_shost, mb_sport, mb_suser, mb_spass, mb_ihost, mb_iport, mb_iuser, mb_ipass, mb_hook))
                    synced_counts["mailboxes"] += 1
            except Exception as ex:
                logger.warning(f"[MONGO SYNC] Error syncing mailboxes: {ex}")

            # 3. Sync service_templates
            try:
                tpl_docs = list(self.db.service_templates.find({}))
                for tpl in tpl_docs:
                    t_id = tpl.get("id") or str(tpl.get("_id"))
                    t_op = tpl.get("operator_id", "")
                    t_owner = (tpl.get("owner_username") or "").strip().lower()
                    t_tenant = tpl.get("tenant_id") or t_op or t_owner
                    t_title = tpl.get("title", "Service Proposal")
                    t_niche = tpl.get("niche", "Commercial Construction")
                    t_subj = tpl.get("subject_template", "")
                    t_body = tpl.get("body_template", "")
                    t_def = 1 if tpl.get("is_default") else 0
                    t_created = tpl.get("created_at", datetime.now(timezone.utc).isoformat())
                    t_updated = tpl.get("updated_at", t_created)

                    conn.execute("""
                        INSERT OR REPLACE INTO service_templates (
                            id, operator_id, owner_username, tenant_id, title, niche,
                            subject_template, body_template, is_default, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, (t_id, t_op, t_owner, t_tenant, t_title, t_niche, t_subj, t_body, t_def, t_created, t_updated))
                    synced_counts["service_templates"] += 1
            except Exception as ex:
                logger.warning(f"[MONGO SYNC] Error syncing service_templates: {ex}")

            # 4. Sync outreach_queue
            try:
                outreach_docs = list(self.db.outreach.find({}))
                for o in outreach_docs:
                    o_id = o.get("id") or o.get("queue_id") or str(o.get("_id"))
                    o_lead = o.get("lead_id", "")
                    o_chan = o.get("channel", "EMAIL")
                    o_recip = o.get("recipient") or o.get("recipient_email") or o.get("primary_email", "")
                    if not o_recip:
                        continue
                    o_comp = o.get("company_name", "")
                    o_subj = o.get("subject", "")
                    o_msg = o.get("message_body") or o.get("body", "")
                    o_stat = (o.get("status") or "PENDING_APPROVAL").upper()
                    o_cntry = o.get("target_country", "Germany")
                    o_tz = o.get("target_timezone", "CET")
                    o_sched = o.get("scheduled_for")
                    o_appr = o.get("approved_by")
                    o_appr_at = o.get("approved_at")
                    o_sent = o.get("sent_at") or o.get("dispatched_at")
                    o_mb = o.get("mailbox_used")
                    o_op = o.get("operator_id", "")
                    o_owner = (o.get("owner_username") or "").strip().lower()
                    o_tenant = o.get("tenant_id") or o_op or o_owner
                    o_open = o.get("opened_at")
                    o_bounce = o.get("bounced_at")
                    o_bn_rsn = o.get("bounce_reason")
                    o_rep = o.get("replied_at")
                    o_rep_snip = o.get("reply_snippet")
                    o_niche = o.get("industry_niche") or o.get("niche", "Commercial Construction")
                    o_created = o.get("created_at", datetime.now(timezone.utc).isoformat())

                    conn.execute("""
                        INSERT OR REPLACE INTO outreach_queue (
                            id, lead_id, channel, recipient, company_name, subject, message_body,
                            status, target_country, target_timezone, scheduled_for, approved_by,
                            approved_at, sent_at, mailbox_used, operator_id, owner_username, tenant_id,
                            opened_at, bounced_at, bounce_reason, replied_at, reply_snippet, industry_niche, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, (o_id, o_lead, o_chan, o_recip, o_comp, o_subj, o_msg, o_stat, o_cntry, o_tz, o_sched,
                          o_appr, o_appr_at, o_sent, o_mb, o_op, o_owner, o_tenant, o_open, o_bounce, o_bn_rsn, o_rep, o_rep_snip, o_niche, o_created))
                    synced_counts["outreach"] += 1
            except Exception as ex:
                logger.warning(f"[MONGO SYNC] Error syncing outreach: {ex}")

            # 5. Sync leads
            try:
                lead_docs = list(self.db.leads.find({}))
                crypto = None
                try:
                    from vault.crypto_vault import get_crypto_vault
                    crypto = get_crypto_vault()
                except Exception:
                    pass

                for l in lead_docs:
                    l_id = l.get("id") or l.get("lead_id") or str(l.get("_id"))
                    l_dom = (l.get("domain") or "").strip().lower()
                    l_email = (l.get("primary_email") or "").strip().lower()
                    if not l_dom and not l_email:
                        continue
                    l_comp = l.get("company_name", l_dom)
                    l_cntry = l.get("country", "Germany")
                    l_city = l.get("city", "")
                    l_niche = l.get("niche", "Commercial Construction")
                    l_tag = l.get("quality_tag", "TIER-1-ESTIMATING")
                    l_score = int(l.get("priority_score", 0))
                    l_op = l.get("operator_id", "")
                    l_owner = (l.get("owner_username") or "").strip().lower()
                    l_tenant = l.get("tenant_id") or l_op or l_owner
                    l_unsub = 1 if l.get("unsubscribed") else 0
                    l_created = l.get("created_at", datetime.now(timezone.utc).isoformat())

                    payload = l.get("encrypted_payload")
                    if not payload and crypto:
                        try:
                            payload = crypto.encrypt_json({
                                "domain": l_dom,
                                "primary_email": l_email,
                                "company_name": l_comp,
                                "city": l_city,
                                "country": l_cntry,
                                "niche": l_niche,
                                "tech_stack": l.get("tech_stack", {})
                            })
                        except Exception:
                            payload = ""

                    conn.execute("""
                        INSERT OR REPLACE INTO vault_leads (
                            id, domain, primary_email, company_name, country, city, niche,
                            quality_tag, priority_score, encrypted_payload, operator_id, owner_username,
                            tenant_id, unsubscribed, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, (l_id, l_dom, l_email, l_comp, l_cntry, l_city, l_niche, l_tag, l_score, payload or "", l_op, l_owner, l_tenant, l_unsub, l_created))
                    synced_counts["leads"] += 1
            except Exception as ex:
                logger.warning(f"[MONGO SYNC] Error syncing leads: {ex}")

            # 6. Sync inbox_replies
            try:
                reply_docs = list(self.db.inbox_replies.find({}))
                synced_counts["inbox_replies"] = 0
                for rep in reply_docs:
                    r_id = rep.get("id") or str(rep.get("_id"))
                    r_lead = rep.get("lead_id", "")
                    r_sender = rep.get("sender_email", "")
                    r_comp = rep.get("company_name", "")
                    r_subj = rep.get("subject", "")
                    r_body = rep.get("message_body", "")
                    r_class = rep.get("classification", "NEUTRAL")
                    r_hot = 1 if rep.get("is_hot_lead") else 0
                    r_ai = rep.get("ai_suggested_reply", "")
                    r_rec = rep.get("received_at", datetime.now(timezone.utc).isoformat())
                    r_stat = rep.get("status", "HOT_LEAD" if r_hot else "REPLIED")
                    r_op = rep.get("operator_id", "")
                    r_owner = (rep.get("owner_username") or "").strip().lower()
                    r_msg = rep.get("message_id")

                    conn.execute("""
                        INSERT OR REPLACE INTO inbox_replies (
                            id, lead_id, sender_email, company_name, subject,
                            message_body, classification, is_hot_lead, ai_suggested_reply,
                            received_at, status, operator_id, owner_username, message_id
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, (r_id, r_lead, r_sender, r_comp, r_subj, r_body, r_class, r_hot, r_ai, r_rec, r_stat, r_op, r_owner, r_msg))
                    synced_counts["inbox_replies"] += 1
            except Exception as ex:
                logger.warning(f"[MONGO SYNC] Error syncing inbox_replies: {ex}")

            conn.commit()

        logger.info(f"[MONGO SYNC] Successfully synced records from MongoDB Atlas to SQLite: {synced_counts}")
        return synced_counts

    def find_outreach_items(
        self,
        current_user: Dict[str, Any],
        operator_id: Optional[str] = None,
        status: Optional[str] = None,
        limit: int = 500,
        workspace_mode: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """
        Queries outreach items from MongoDB Atlas.
        Enforces strict per-user/admin isolation and workspace_mode partitioning.
        """
        self._ensure_connected()
        if self.db is None:
            return []

        scope_filter = self.build_scope_filter(current_user=current_user, operator_id=operator_id)
        final_query = dict(scope_filter) if scope_filter else {}
        mf = build_mode_filter(workspace_mode)
        if mf:
            final_query = {"$and": [final_query, mf]} if final_query else mf
        if status:
            final_query = {"$and": [final_query, {"status": {"$regex": f"^{status}$", "$options": "i"}}]} if final_query else {"status": {"$regex": f"^{status}$", "$options": "i"}}

        try:
            sort_dir = pymongo.DESCENDING if pymongo else -1
            cursor = self.db.outreach.find(final_query).sort("created_at", sort_dir).limit(limit)
            items = []
            for doc in cursor:
                d = dict(doc)
                d.pop("_id", None)
                item_id = d.get("id") or d.get("queue_id") or str(d.get("_id") or "")
                d["id"] = item_id
                d.setdefault("queue_id", item_id)
                d.setdefault("lead_id", d.get("lead_id", ""))
                d.setdefault("channel", d.get("channel", "EMAIL"))
                d.setdefault("recipient", d.get("recipient") or d.get("recipient_email") or d.get("primary_email", ""))
                d.setdefault("company_name", d.get("company_name", ""))
                d.setdefault("subject", d.get("subject", ""))
                d.setdefault("message_body", d.get("message_body") or d.get("body", ""))
                d.setdefault("status", (d.get("status") or "PENDING_APPROVAL").upper())
                d.setdefault("target_country", d.get("target_country", "Germany"))
                d.setdefault("target_timezone", d.get("target_timezone", "CET"))
                d.setdefault("industry_niche", d.get("industry_niche") or d.get("niche", "Commercial Construction"))
                d.setdefault("niche", d["industry_niche"])
                d.setdefault("quality_tag", d.get("quality_tag", "TIER-1-ESTIMATING"))
                d.setdefault("priority_score", d.get("priority_score", 0))
                d["workspace_mode"] = normalize_workspace_mode(d.get("workspace_mode"))
                if not d.get("website_url") and d.get("domain"):
                    d["website_url"] = f"https://{d['domain']}"
                d.setdefault("website_url", d.get("website_url", ""))
                if not d.get("phone_number"):
                    p_l = d.get("phone_numbers") or []
                    d["phone_number"] = str(p_l[0]).strip() if p_l else (d.get("phone") or "N/A")
                d.setdefault("phone", d["phone_number"])
                items.append(d)
            return items
        except Exception as ex:
            logger.warning(f"[MONGO] find_outreach_items error: {ex}")
            return []

    def find_mailboxes(
        self,
        current_user: Dict[str, Any],
        operator_id: Optional[str] = None,
        include_secrets: bool = False,
        workspace_mode: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """
        Queries mailboxes from MongoDB Atlas.
        Enforces strict per-user/admin isolation, optional workspace_mode filtering, and masks SMTP/IMAP passwords unless include_secrets=True.
        """
        self._ensure_connected()
        if self.db is None:
            return []

        scope_filter = self.build_scope_filter(current_user=current_user, operator_id=operator_id, allow_global=False)
        mf = build_mode_filter(workspace_mode, allow_shared=True)
        final_q = {"$and": [scope_filter, mf]} if (scope_filter and mf) else (mf or scope_filter)
        try:
            cursor = self.db.mailboxes.find(final_q)
            today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            items = []
            for doc in cursor:
                d = dict(doc)
                d.pop("_id", None)
                mb_id = d.get("id") or d.get("mailbox_id") or str(d.get("_id") or "")
                d["id"] = mb_id
                d.setdefault("mailbox_id", mb_id)
                d.setdefault("email_address", d.get("email_address", ""))
                d.setdefault("display_name", d.get("display_name", ""))
                d.setdefault("domain", d.get("domain", ""))
                daily = int(d.get("daily_limit", 45))
                if d.get("last_reset_date") and str(d.get("last_reset_date")) != today_str:
                    sent = 0
                    d["last_reset_date"] = today_str
                    try:
                        self.db.mailboxes.update_one(
                            {"$or": [{"id": mb_id}, {"mailbox_id": mb_id}]},
                            {"$set": {"sent_today": 0, "last_reset_date": today_str}},
                        )
                    except Exception:
                        pass
                else:
                    sent = int(d.get("sent_today", 0))
                d["daily_limit"] = daily
                d["sent_today"] = sent
                d["remaining_quota"] = max(0, daily - sent)
                d.setdefault("is_active", int(d.get("is_active", 1)))
                d.setdefault("operator_id", d.get("operator_id", ""))
                d.setdefault("owner_username", d.get("owner_username", ""))
                d.setdefault("tenant_id", d.get("tenant_id") or d["operator_id"] or d["owner_username"])
                d["has_smtp_password"] = bool(d.get("smtp_password"))
                d["has_imap_password"] = bool(d.get("imap_password"))
                d["has_oauth_token"] = bool(d.get("oauth_access_token") or d.get("oauth_refresh_token"))
                d["has_oauth_client_secret"] = bool(d.get("oauth_client_secret"))
                d["workspace_mode"] = (d.get("workspace_mode") or "google").strip().lower()
                d.setdefault("inbound_webhook_url", "")
                if not d.get("provider"):
                    em_l = (d.get("email_address") or "").lower()
                    sh_l = (d.get("smtp_host") or "").lower()
                    wh_l = (d.get("webhook_url") or "").lower()
                    if "office365" in sh_l or "outlook." in sh_l or "graph.microsoft.com" in sh_l or "logic.azure.com" in wh_l or em_l.endswith(("@outlook.com", "@hotmail.com", "@live.com", "@msn.com")):
                        d["provider"] = "microsoft365"
                    elif "gmail" in em_l or "googlemail" in em_l or "gmail" in sh_l or "script.google.com" in wh_l:
                        d["provider"] = "google"
                    else:
                        d["provider"] = "custom_smtp"
                elif str(d.get("provider")).strip().lower() == "gmail":
                    d["provider"] = "google"
                if not include_secrets:
                    d["smtp_password"] = ""
                    d["imap_password"] = ""
                    d["oauth_access_token"] = ""
                    d["oauth_refresh_token"] = ""
                    d["oauth_client_secret"] = ""
                items.append(d)
            return items
        except Exception as ex:
            logger.warning(f"[MONGO] find_mailboxes error: {ex}")
            return []

    def find_templates(
        self,
        current_user: Dict[str, Any],
        operator_id: Optional[str] = None,
        workspace_mode: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """
        Queries proposal templates from MongoDB Atlas scoped by user & workspace_mode.
        """
        self._ensure_connected()
        if self.db is None:
            return []

        scope_filter = self.build_scope_filter(current_user=current_user, operator_id=operator_id, allow_global=False)
        mf = build_mode_filter(workspace_mode, allow_shared=True)
        final_q = {"$and": [scope_filter, mf]} if (scope_filter and mf) else (mf or scope_filter)
        try:
            cursor = self.db.service_templates.find(final_q).sort([("is_default", -1), ("title", 1)])
            items = []
            for doc in cursor:
                d = dict(doc)
                d.pop("_id", None)
                t_id = d.get("id") or str(d.get("_id") or "")
                d["id"] = t_id
                d.setdefault("operator_id", d.get("operator_id", ""))
                d.setdefault("owner_username", d.get("owner_username", ""))
                d.setdefault("tenant_id", d.get("tenant_id") or d["operator_id"] or d["owner_username"])
                d.setdefault("title", d.get("title", ""))
                d.setdefault("niche", d.get("niche", "Commercial Construction"))
                d.setdefault("subject_template", d.get("subject_template", ""))
                d.setdefault("body_template", d.get("body_template", ""))
                d.setdefault("is_default", 1 if d.get("is_default") else 0)
                d["workspace_mode"] = normalize_workspace_mode(d.get("workspace_mode"))
                items.append(d)
            return items
        except Exception as ex:
            logger.warning(f"[MONGO] find_templates error: {ex}")
            return []

    def find_all_users(self, is_admin: bool = False) -> List[Dict[str, Any]]:
        """
        Queries users from MongoDB Atlas with sensitive password_hash stripped.
        """
        self._ensure_connected()
        if self.db is None:
            return []
        try:
            cursor = self.db.users.find({}).sort([("role", 1), ("created_at", -1)])
            results = []
            for doc in cursor:
                d = dict(doc)
                d.pop("_id", None)
                d.pop("password_hash", None)
                u_id = d.get("id") or str(d.get("_id") or "")
                d["id"] = u_id
                d.setdefault("tenant_id", d.get("tenant_id") or u_id)
                d.setdefault("username", d.get("username", ""))
                d.setdefault("role", d.get("role", "operator"))
                d.setdefault("full_name", d.get("full_name", d["username"]))
                d.setdefault("email", d.get("email", f"{d['username']}@nexus-pulse.io"))
                d.setdefault("is_active", int(d.get("is_active", 1)))
                d.setdefault("device_lock_id", d.get("device_lock_id"))
                d.setdefault("device_lock_enabled", int(d.get("device_lock_enabled", 1)))
                d.setdefault("expiry_date", d.get("expiry_date", "2099-12-31 23:59:59"))
                d.setdefault("daily_scrape_quota", int(d.get("daily_scrape_quota", 5000 if d["role"] == "admin" else 200)))
                d.setdefault("daily_send_quota", int(d.get("daily_send_quota", 1000 if d["role"] == "admin" else 50)))
                d.setdefault("license_key", d.get("license_key", ""))
                is_adm_u = (d["role"] == "admin")
                d["bluebook_access"] = bool(is_adm_u or d.get("bluebook_access", False))
                d["linkedin_access"] = bool(is_adm_u or d.get("linkedin_access", False))
                d["default_mode"] = d.get("default_mode") or "google"
                d.setdefault("trial_active", int(d.get("trial_active", 0)))
                d.setdefault("trial_status", d.get("trial_status", "permanent" if is_adm_u else "pending"))
                d.setdefault("trial_expires_at", d.get("trial_expires_at"))
                d.setdefault("subscription_status", d.get("subscription_status", "active" if is_adm_u else "none"))
                d.setdefault("subscription_plan", d.get("subscription_plan", ""))
                d.setdefault("subscription_expires_at", d.get("subscription_expires_at"))
                d.setdefault("daily_scrapes_today", int(d.get("daily_scrapes_today", 0)))
                d.setdefault("daily_sends_today", int(d.get("daily_sends_today", 0)))
                d.setdefault("usage_reset_date", d.get("usage_reset_date", ""))
                results.append(d)
            return results
        except Exception as ex:
            logger.warning(f"[MONGO] find_all_users error: {ex}")
            return []

    def find_all_leads(
        self,
        current_user: Dict[str, Any],
        operator_id: Optional[str] = None,
        limit: int = 500,
        workspace_mode: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Queries leads from MongoDB Atlas with strict tenant scope & workspace_mode filter."""
        self._ensure_connected()
        if self.db is None:
            return []
        scope_filter = self.build_scope_filter(current_user=current_user, operator_id=operator_id)
        mf = build_mode_filter(workspace_mode)
        final_q = {"$and": [scope_filter, mf]} if (scope_filter and mf) else (mf or scope_filter)
        try:
            sort_dir = pymongo.DESCENDING if pymongo else -1
            cursor = self.db.leads.find(final_q).sort("created_at", sort_dir).limit(limit)
            results = []
            for doc in cursor:
                d = dict(doc)
                d.pop("_id", None)
                lid = d.get("id") or d.get("lead_id") or str(d.get("_id") or "")
                d["id"] = lid
                d.setdefault("lead_id", lid)
                d["workspace_mode"] = normalize_workspace_mode(d.get("workspace_mode"))
                if not d.get("website_url") and d.get("domain"):
                    d["website_url"] = f"https://{d['domain']}"
                d.setdefault("website_url", d.get("website_url", ""))
                if not d.get("phone_number"):
                    p_l = d.get("phone_numbers") or []
                    d["phone_number"] = str(p_l[0]).strip() if p_l else (d.get("phone") or "N/A")
                d.setdefault("phone", d["phone_number"])
                results.append(d)
            return results
        except Exception as ex:
            logger.warning(f"[MONGO] find_all_leads error: {ex}")
            return []

    def purge_all(self, force: bool = False) -> Dict[str, int]:
        """
        Permanently purges all documents across all collections in MongoDB.
        Allowed in test fixtures or when force=True is explicitly supplied.
        Always re-enforces unique indexes after purging.
        """
        is_test_env = bool(
            os.getenv("PYTEST_CURRENT_TEST") or
            os.getenv("NEXUS_TEST_MODE") or
            os.getenv("TESTING") or
            self.is_mock
        )
        if not is_test_env and not force:
            logger.warning("[MONGO PURGE] purge_all blocked in production without force=True.")
            return {}

        self._ensure_connected()
        counts = {}
        if self.db is None:
            return counts

        collections_to_purge = [
            "leads", "users", "outreach", "mailboxes", "logs",
            "inbox_replies", "blacklist", "service_templates", "dedup_registry"
        ]
        for coll_name in collections_to_purge:
            try:
                cnt = self.db[coll_name].count_documents({})
                self.db[coll_name].delete_many({})
                counts[coll_name] = cnt
            except Exception as ex:
                logger.warning(f"[MONGO PURGE] Notice on {coll_name}: {ex}")

        # Ensure all indexes and constraints are fresh and intact
        self._ensure_unique_indexes()

        logger.info(f"[MONGO] Cleaned up MongoDB collections: {counts}")
        return counts


_global_mongo_engine = None

def get_mongo_engine() -> MongoDatabaseEngine:
    global _global_mongo_engine
    if _global_mongo_engine is None:
        _global_mongo_engine = MongoDatabaseEngine()
    return _global_mongo_engine
