"""
jarviscore.integrations.seed_registry
========================================
Bulk-registers all 150 connected-app system bundles (~1,200 atoms) into the
JarvisCore FunctionRegistry so CoderSubAgent can JIT-compile
{System}Capabilities bundles on demand.

Run once on startup, or call seed_registry() programmatically:

    from jarviscore.integrations.seed_registry import seed_registry
    from jarviscore.execution.code_registry import FunctionRegistry

    registry = FunctionRegistry()
    report = seed_registry(registry)
    print(report)

Sources:
  - 7 providers originally authored in JarvisCore (verified)
  - 12 providers authored as JarvisCore candidate atoms
  - 132 providers from a production function registry, each hand-verified
    against the official vendor API documentation (verified)
"""
from __future__ import annotations

import ast
import hashlib
import json
import logging
import os
from collections import deque
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

# Location of all atom files
_ATOMS_DIR = Path(__file__).parent / "atoms"

# ─────────────────────────────────────────────────────────────────────────────
# Provider metadata — maps system_name → {category, capabilities, status, auth_type}
# The atom .py files are under atoms/{system_name}/{function_name}.py
# ─────────────────────────────────────────────────────────────────────────────

PROVIDER_META: Dict[str, Dict[str, Any]] = {
    # ── EXTERNALLY VERIFIED (production-tested) ──────────────────────────
    "slack": {
        "category": "communication",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["messaging", "channels", "users", "reactions"],
    },
    "slack_app": {
        "category": "communication",
        "auth_type": "api_key",
        "status": "verified",
        "capabilities": ["socket_mode"],
    },
    "github": {
        "category": "development",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["issues", "pull_requests", "repositories", "files", "comments"],
    },
    "linear": {
        "category": "development",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["issues", "teams", "projects", "search"],
    },
    "jira": {
        "category": "development",
        "auth_type": "basic_auth",
        "status": "verified",
        "capabilities": ["issues", "projects", "tickets"],
    },
    "notion": {
        "category": "productivity",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["pages", "blocks", "databases", "search"],
    },
    "google_drive": {
        "category": "productivity",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["files", "folders", "upload", "download", "sharing"],
    },
    "airtable": {
        "category": "productivity",
        "auth_type": "api_key",
        "status": "verified",
        "capabilities": ["records", "tables", "bases", "search"],
    },

    # ── NEW ATOMS (candidate — will promote to verified after first successful run) ─
    "floo": {
        "category": "devops",
        "auth_type": "api_key",
        "status": "candidate",
        "capabilities": ["deploy", "apps", "status", "hosting"],
    },
    "gmail": {
        "category": "communication",
        "auth_type": "oauth2",
        "status": "candidate",
        "capabilities": ["email_send", "email_read", "drafts"],
    },
    "sendgrid": {
        "category": "communication",
        "auth_type": "api_key",
        "status": "candidate",
        "capabilities": ["email_send", "stats"],
    },
    "brevo": {
        "category": "communication",
        "auth_type": "api_key",
        "status": "candidate",
        "capabilities": ["email_send", "contacts"],
    },
    "mailchimp": {
        "category": "communication",
        "auth_type": "api_key",
        "status": "candidate",
        "capabilities": ["subscribers", "campaigns", "lists"],
    },
    "google_sheets": {
        "category": "productivity",
        "auth_type": "oauth2",
        "status": "candidate",
        "capabilities": ["read", "write", "append"],
    },
    "google_calendar": {
        "category": "productivity",
        "auth_type": "oauth2",
        "status": "candidate",
        "capabilities": ["events", "create_event", "delete_event"],
    },
    "hubspot": {
        "category": "crm",
        "auth_type": "oauth2",
        "status": "candidate",
        "capabilities": ["contacts", "deals", "companies", "crm"],
    },
    "salesforce": {
        "category": "crm",
        "auth_type": "oauth2",
        "status": "candidate",
        "capabilities": ["contacts", "leads", "opportunities", "soql"],
    },
    "apollo": {
        "category": "crm",
        "auth_type": "api_key",
        "status": "candidate",
        "capabilities": ["people_search", "companies", "leads", "prospecting"],
    },
    "stripe": {
        "category": "finance",
        "auth_type": "api_key",
        "status": "candidate",
        "capabilities": ["invoices", "charges", "customers", "balance"],
    },
    "quickbooks": {
        "category": "finance",
        "auth_type": "oauth2",
        "status": "candidate",
        "capabilities": ["profit_and_loss", "invoices", "expenses", "balance_sheet"],
    },
    "serper": {
        "category": "search",
        "auth_type": "api_key",
        "status": "candidate",
        "capabilities": ["web_search", "news_search"],
    },

    # ── SEED REGISTRY (production-verified) ───────────
    "zoom": {
        "category": "communication",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["meetings", "users", "recordings"],
    },
    "discord": {
        "category": "communication",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["messages", "channels", "users"],
    },
    "webex": {
        "category": "communication",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["messages", "rooms", "users"],
    },
    "msgraph": {
        "category": "communication",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["email", "calendar", "teams_chat", "files"],
    },
    "confluence": {
        "category": "productivity",
        "auth_type": "basic_auth",
        "status": "verified",
        "capabilities": ["pages", "spaces", "search"],
    },
    "clickup": {
        "category": "productivity",
        "auth_type": "api_key",
        "status": "verified",
        "capabilities": ["tasks", "lists", "spaces"],
    },
    "todoist": {
        "category": "productivity",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["tasks", "projects", "sections"],
    },
    "dropbox": {
        "category": "productivity",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["files", "folders", "sharing"],
    },
    "youtube": {
        "category": "content",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["videos", "playlists", "channels"],
    },
    "reddit": {
        "category": "content",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["posts", "subreddits", "comments"],
    },
    "twitter": {
        "category": "content",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["tweets", "likes", "replies"],
    },
    "linkedin": {
        "category": "content",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["posts", "profile", "connections"],
    },
    "linkedin_ads": {
        "category": "advertising",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["campaigns", "creatives", "analytics"],
    },
    "dynamics": {
        "category": "crm",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["accounts", "contacts", "opportunities"],
    },
    "oracle_cx": {
        "category": "crm",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["accounts", "contacts", "leads"],
    },
    "netsuite": {
        "category": "erp",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["invoices", "vendors", "customers", "items"],
    },
    "odoo": {
        "category": "erp",
        "auth_type": "api_key",
        "status": "verified",
        "capabilities": ["leads", "employees", "invoices"],
    },
    "sap": {
        "category": "erp",
        "auth_type": "basic_auth",
        "status": "verified",
        "capabilities": ["purchase_orders", "sales_orders", "vendors"],
    },
    "oracle_erp": {
        "category": "erp",
        "auth_type": "basic_auth",
        "status": "verified",
        "capabilities": ["invoices", "journals", "purchase_orders"],
    },
    "freshbooks": {
        "category": "finance",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["invoices", "clients", "expenses"],
    },
    "zoho_books": {
        "category": "finance",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["invoices", "customers", "bills"],
    },
    "zoho_people": {
        "category": "hr",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["employees", "forms", "attendance"],
    },
    "zoho_shifts": {
        "category": "hr",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["shifts", "schedules"],
    },
    "bamboo": {
        "category": "devops",
        "auth_type": "api_key",
        "status": "verified",
        "capabilities": ["builds", "plans", "deployments"],
    },
    "azure_storage": {
        "category": "storage",
        "auth_type": "api_key",
        "status": "verified",
        "capabilities": ["blobs", "containers", "files"],
    },
    "openmrs": {
        "category": "healthcare",
        "auth_type": "basic_auth",
        "status": "verified",
        "capabilities": ["patients", "encounters", "observations"],
    },
    "kra": {
        "category": "government",
        "auth_type": "api_key",
        "status": "verified",
        "capabilities": ["pin_check", "tax_obligations", "compliance"],
    },
    # ── HAND-AUDITED PORT FROM THE PRODUCTION FUNCTION REGISTRY ─────────
    # Every provider below was verified atom-by-atom against the official
    # vendor API documentation before import.
    "activecampaign": {
        "category": "crm",
        "auth_type": "api_key",
        "status": "verified",
        "capabilities": ["contacts", "deals", "lists", "records"],
    },
    "africas_talking": {
        "category": "communication",
        "auth_type": "api_key",
        "status": "verified",
        "capabilities": ["messages"],
    },
    "agilecrm": {
        "category": "crm",
        "auth_type": "api_key",
        "status": "verified",
        "capabilities": ["accounts", "contacts", "deals", "records"],
    },
    "amazon_s3": {
        "category": "storage",
        "auth_type": "api_key",
        "status": "verified",
        "capabilities": ["objects"],
    },
    "amplitude": {
        "category": "analytics",
        "auth_type": "api_key",
        "status": "verified",
        "capabilities": ["events", "users"],
    },
    "asana": {
        "category": "project_management",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["projects", "records", "tasks", "users"],
    },
    "assembla": {
        "category": "development",
        "auth_type": "api_key",
        "status": "verified",
        "capabilities": ["pipelines", "projects", "records"],
    },
    "attio": {
        "category": "crm",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["accounts", "contacts", "deals", "records"],
    },
    "backblaze_b2": {
        "category": "storage",
        "auth_type": "basic_auth",
        "status": "verified",
        "capabilities": ["files", "folders"],
    },
    "beanstalk": {
        "category": "development",
        "auth_type": "api_key",
        "status": "verified",
        "capabilities": ["builds", "pipelines", "projects", "records"],
    },
    "box": {
        "category": "storage",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["files", "folders", "records"],
    },
    "capsulecrm": {
        "category": "crm",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["accounts", "contacts", "deals", "records"],
    },
    "circleci": {
        "category": "devops",
        "auth_type": "api_key",
        "status": "verified",
        "capabilities": ["builds", "pipelines", "projects"],
    },
    "close": {
        "category": "crm",
        "auth_type": "api_key",
        "status": "verified",
        "capabilities": ["accounts", "contacts", "deals", "records"],
    },
    "coda": {
        "category": "productivity",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["projects", "records", "tasks"],
    },
    "crisp": {
        "category": "support",
        "auth_type": "api_key",
        "status": "verified",
        "capabilities": ["conversations", "messages", "records"],
    },
    "drift": {
        "category": "support",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["conversations", "messages"],
    },
    "dropbox_sign": {
        "category": "productivity",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["files", "folders", "records"],
    },
    "egnyte": {
        "category": "storage",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["files", "folders", "records"],
    },
    "etsy": {
        "category": "ecommerce",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["customers", "orders", "products", "records"],
    },
    "folk": {
        "category": "crm",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["accounts", "contacts", "deals", "records"],
    },
    "freedcamp": {
        "category": "project_management",
        "auth_type": "api_key",
        "status": "verified",
        "capabilities": ["projects", "tasks"],
    },
    "freshchat": {
        "category": "support",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["conversations", "messages"],
    },
    "freshsales": {
        "category": "crm",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["accounts", "contacts", "deals", "records"],
    },
    "fullstory": {
        "category": "analytics",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["events", "records", "reports"],
    },
    "gcs": {
        "category": "storage",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["files", "folders", "records"],
    },
    "gitlab": {
        "category": "development",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["issues", "merge_requests", "projects", "records"],
    },
    "google_ads": {
        "category": "advertising",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["ad_groups", "ads", "campaign_budgets", "campaigns", "keywords", "records"],
    },
    "google_analytics": {
        "category": "analytics",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["reports"],
    },
    "google_chat": {
        "category": "communication",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["conversations", "messages"],
    },
    "google_maps": {
        "category": "geo",
        "auth_type": "api_key",
        "status": "verified",
        "capabilities": ["records"],
    },
    "google_people": {
        "category": "productivity",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["contacts", "directory_peoples", "user_profiles"],
    },
    "gorgias": {
        "category": "support",
        "auth_type": "api_key",
        "status": "verified",
        "capabilities": ["conversations", "messages"],
    },
    "height": {
        "category": "project_management",
        "auth_type": "api_key",
        "status": "verified",
        "capabilities": ["projects", "records", "tasks"],
    },
    "infobip": {
        "category": "productivity",
        "auth_type": "api_key",
        "status": "verified",
        "capabilities": ["conversations", "messages", "records"],
    },
    "insightly": {
        "category": "crm",
        "auth_type": "api_key",
        "status": "verified",
        "capabilities": ["accounts", "contacts", "deals", "records"],
    },
    "intercom": {
        "category": "support",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["companies", "companys", "contacts", "conversations", "records"],
    },
    "jenkins": {
        "category": "devops",
        "auth_type": "api_key",
        "status": "verified",
        "capabilities": ["builds", "pipelines", "projects", "records"],
    },
    "jumia_seller_center": {
        "category": "ecommerce",
        "auth_type": "api_key",
        "status": "verified",
        "capabilities": ["orders", "products", "records"],
    },
    "keap": {
        "category": "crm",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["accounts", "contacts", "deals", "records"],
    },
    "kissmetrics": {
        "category": "analytics",
        "auth_type": "api_key",
        "status": "verified",
        "capabilities": ["events", "products", "records", "reports"],
    },
    "klaviyo": {
        "category": "marketing",
        "auth_type": "api_key",
        "status": "verified",
        "capabilities": ["events", "profiles", "records", "reports"],
    },
    "less_annoying_crm": {
        "category": "crm",
        "auth_type": "api_key",
        "status": "verified",
        "capabilities": ["accounts", "contacts", "deals", "records"],
    },
    "liquidplanner": {
        "category": "project_management",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["projects", "records", "tasks"],
    },
    "livechat": {
        "category": "support",
        "auth_type": "api_key",
        "status": "verified",
        "capabilities": ["conversations", "messages", "records"],
    },
    "logrocket": {
        "category": "analytics",
        "auth_type": "api_key",
        "status": "verified",
        "capabilities": ["events", "records", "reports"],
    },
    "matomo": {
        "category": "analytics",
        "auth_type": "api_key",
        "status": "verified",
        "capabilities": ["events", "records", "reports"],
    },
    "mattermost": {
        "category": "communication",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["conversations", "messages", "records"],
    },
    "mixpanel": {
        "category": "analytics",
        "auth_type": "api_key",
        "status": "verified",
        "capabilities": ["events", "profiles", "records"],
    },
    "monday": {
        "category": "project_management",
        "auth_type": "api_key",
        "status": "verified",
        "capabilities": ["boards", "items", "records"],
    },
    "nifty": {
        "category": "project_management",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["projects", "tasks"],
    },
    "nimble": {
        "category": "crm",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["accounts", "contacts", "deals", "records"],
    },
    "nutshell": {
        "category": "crm",
        "auth_type": "api_key",
        "status": "verified",
        "capabilities": ["accounts", "contacts", "deals", "records"],
    },
    "okta": {
        "category": "identity",
        "auth_type": "api_key",
        "status": "verified",
        "capabilities": ["apps", "groups", "records", "users"],
    },
    "pagerduty": {
        "category": "productivity",
        "auth_type": "api_key",
        "status": "verified",
        "capabilities": ["incidents", "records", "services", "users"],
    },
    "paystack": {
        "category": "payments",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["customers", "plans", "records", "transactions"],
    },
    "pendo": {
        "category": "analytics",
        "auth_type": "api_key",
        "status": "verified",
        "capabilities": ["events", "records", "reports"],
    },
    "perforce": {
        "category": "development",
        "auth_type": "basic_auth",
        "status": "verified",
        "capabilities": ["projects", "records"],
    },
    "phabricator": {
        "category": "development",
        "auth_type": "api_key",
        "status": "verified",
        "capabilities": ["builds", "pipelines", "projects", "records"],
    },
    "pipedrive": {
        "category": "crm",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["deals", "organizations", "persons", "records"],
    },
    "pivotal_tracker": {
        "category": "project_management",
        "auth_type": "api_key",
        "status": "verified",
        "capabilities": ["projects", "records", "tasks"],
    },
    "plausible": {
        "category": "analytics",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["events", "records", "reports"],
    },
    "podio": {
        "category": "project_management",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["projects", "records", "tasks"],
    },
    "posthog": {
        "category": "analytics",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["events", "records", "reports"],
    },
    "prembly": {
        "category": "identity",
        "auth_type": "api_key",
        "status": "verified",
        "capabilities": ["items", "records"],
    },
    "prestashop": {
        "category": "ecommerce",
        "auth_type": "api_key",
        "status": "verified",
        "capabilities": ["customers", "orders", "products", "records"],
    },
    "proofhub": {
        "category": "project_management",
        "auth_type": "api_key",
        "status": "verified",
        "capabilities": ["projects", "records", "tasks"],
    },
    "reddit_ads": {
        "category": "advertising",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["ads", "campaigns", "records"],
    },
    "rocket_chat": {
        "category": "communication",
        "auth_type": "api_key",
        "status": "verified",
        "capabilities": ["conversations", "messages", "records"],
    },
    "safaricom_mpesa": {
        "category": "payments",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["orders", "records"],
    },
    "sage_business_cloud_accounting": {
        "category": "finance",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["contacts", "invoices", "payments", "records"],
    },
    "sage_pastel": {
        "category": "finance",
        "auth_type": "api_key",
        "status": "verified",
        "capabilities": ["contacts", "invoices", "payments", "records"],
    },
    "salesflare": {
        "category": "crm",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["accounts", "contacts", "deals", "records"],
    },
    "segment": {
        "category": "analytics",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["destinations", "records", "sources"],
    },
    "shift4shop": {
        "category": "ecommerce",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["customers", "orders", "products", "records"],
    },
    "shopify": {
        "category": "ecommerce",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["customers", "orders", "products", "records"],
    },
    "shortcut": {
        "category": "project_management",
        "auth_type": "api_key",
        "status": "verified",
        "capabilities": ["projects", "records", "tasks"],
    },
    "simplepay": {
        "category": "hr",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["customers", "orders", "records"],
    },
    "snapchat_ads": {
        "category": "advertising",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["ads", "campaigns", "records"],
    },
    "sourceforge": {
        "category": "development",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["projects", "records"],
    },
    "sourcegraph": {
        "category": "development",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["records"],
    },
    "square": {
        "category": "payments",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["customers", "orders", "payments", "records"],
    },
    "streak": {
        "category": "crm",
        "auth_type": "api_key",
        "status": "verified",
        "capabilities": ["accounts", "contacts", "deals", "records"],
    },
    "targetprocess": {
        "category": "project_management",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["projects", "records", "tasks"],
    },
    "tawkto": {
        "category": "support",
        "auth_type": "basic_auth",
        "status": "verified",
        "capabilities": ["conversations", "records"],
    },
    "teamcity": {
        "category": "devops",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["builds", "projects", "records"],
    },
    "telegram": {
        "category": "communication",
        "auth_type": "api_key",
        "status": "verified",
        "capabilities": ["messages", "records", "updates"],
    },
    "tiktok_ads": {
        "category": "advertising",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["ads", "campaigns", "records"],
    },
    "travis_ci": {
        "category": "devops",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["builds", "projects", "records"],
    },
    "trello": {
        "category": "project_management",
        "auth_type": "api_key",
        "status": "verified",
        "capabilities": ["boards", "cards", "lists", "records"],
    },
    "twilio": {
        "category": "communication",
        "auth_type": "basic_auth",
        "status": "verified",
        "capabilities": ["calls", "messages", "records"],
    },
    "twitter_ads": {
        "category": "advertising",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["ads", "campaigns", "records"],
    },
    "wave_accounting": {
        "category": "finance",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["contacts", "invoices", "payments", "records"],
    },
    "what3words": {
        "category": "geo",
        "auth_type": "api_key",
        "status": "verified",
        "capabilities": ["items", "records"],
    },
    "whatsapp_business": {
        "category": "communication",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["messages", "records"],
    },
    "wix_stores": {
        "category": "ecommerce",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["customers", "orders", "products", "records"],
    },
    "woocommerce": {
        "category": "ecommerce",
        "auth_type": "api_key",
        "status": "verified",
        "capabilities": ["customers", "orders", "products", "records"],
    },
    "wordpress": {
        "category": "cms",
        "auth_type": "api_key",
        "status": "verified",
        "capabilities": ["pages", "posts", "records", "users"],
    },
    "workfront": {
        "category": "project_management",
        "auth_type": "api_key",
        "status": "verified",
        "capabilities": ["projects", "records", "tasks"],
    },
    "wrike": {
        "category": "project_management",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["projects", "records", "tasks"],
    },
    "xero": {
        "category": "finance",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["contacts", "invoices", "payments", "records"],
    },
    "zendesk_chat": {
        "category": "support",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["agents", "chats", "records"],
    },
    "zoho_crm": {
        "category": "crm",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["contacts", "deals", "leads", "records"],
    },
    "zoho_desk": {
        "category": "productivity",
        "auth_type": "oauth2",
        "status": "verified",
        "capabilities": ["contacts", "departments", "records", "tickets"],
    },
}


def seed_registry(
    registry,
    systems: Optional[List[str]] = None,
    overwrite_verified: bool = False,
    missing_only: bool = False,
) -> Dict[str, Any]:
    """
    Bulk-register all atom functions into the FunctionRegistry.

    Args:
        registry:           FunctionRegistry instance
        systems:            Optional list of system names to seed (default: all 18)
        overwrite_verified: If False (default), skip atoms already at verified/golden stage
        missing_only:       Register only atom names absent from the registry

    Returns:
        Report dict with registered, skipped, failed counts and details
    """
    target_systems = systems or list(PROVIDER_META.keys())
    report = {
        "registered": [],
        "skipped": [],
        "failed": [],
        "total_atoms": 0,
    }

    for system in target_systems:
        meta = PROVIDER_META.get(system)
        if not meta:
            logger.warning("[Seed] Unknown system: %s — skipping", system)
            report["skipped"].append({"system": system, "reason": "not in PROVIDER_META"})
            continue

        atom_dir = _ATOMS_DIR / system
        if not atom_dir.exists():
            logger.warning("[Seed] No atom directory for system=%s at %s", system, atom_dir)
            report["skipped"].append({"system": system, "reason": "no atom directory"})
            continue

        atom_files = [p for p in sorted(atom_dir.glob("*.py")) if not p.name.startswith("__")]
        if not atom_files:
            logger.warning("[Seed] No .py atoms found for system=%s", system)
            report["skipped"].append({"system": system, "reason": "no atom .py files"})
            continue

        for atom_path in atom_files:
            function_name = atom_path.stem  # filename without .py
            report["total_atoms"] += 1
            source = atom_path.read_text(encoding="utf-8")
            existing_metadata = (
                registry.get_function_metadata(function_name)
                if registry.has_function(function_name) else None
            )

            if missing_only and existing_metadata:
                from jarviscore.execution.atom_contract import read_contract

                existing_source = registry.get_function_code(function_name) or ""
                shipped_hash = hashlib.sha256(source.encode("utf-8")).hexdigest()
                existing_hash = hashlib.sha256(
                    existing_source.encode("utf-8")
                ).hexdigest()
                if existing_hash == shipped_hash:
                    # Identical source reads as an identical contract, and the
                    # rule below skips every converged atom whatever its
                    # contract says. Parsing both only cost every start seconds.
                    report["skipped"].append({
                        "function": function_name,
                        "system": system,
                        "reason": "already registered",
                    })
                    continue
                existing_contract = read_contract(
                    existing_source, system=system, expected_name=function_name
                )
                shipped_contract = read_contract(
                    source, system=system, expected_name=function_name
                )
                catalogue_managed = bool(
                    existing_metadata.get("catalogue_managed")
                    or (
                        existing_metadata.get("agent_id") is None
                        and existing_metadata.get("repair_of_version") is None
                    )
                )
                current_catalogue_hash = existing_metadata.get(
                    "catalogue_source_hash"
                )
                repaired_since_seed = bool(
                    existing_metadata.get("repair_of_version")
                    or (
                        current_catalogue_hash
                        and current_catalogue_hash != existing_hash
                    )
                )
                converged = existing_hash == shipped_hash
                if (
                    not shipped_contract.ok
                    or (existing_contract.ok and (
                        converged or not catalogue_managed or repaired_since_seed
                    ))
                ):
                    report["skipped"].append({
                        "function": function_name,
                        "system": system,
                        "reason": "already registered",
                    })
                    continue

            # Skip if already at verified/golden and overwrite not requested
            if not overwrite_verified and existing_metadata and not missing_only:
                if existing_metadata.get("registry_stage") in ("verified", "golden"):
                    logger.debug(
                        "[Seed] Skipping %s (already %s)",
                        function_name, existing_metadata["registry_stage"],
                    )
                    report["skipped"].append({
                        "function": function_name,
                        "system": system,
                        "reason": f"already {existing_metadata['registry_stage']}",
                    })
                    continue

            # Read and validate syntax
            try:
                tree = ast.parse(source)
            except SyntaxError as e:
                logger.error("[Seed] Syntax error in %s: %s", atom_path, e)
                report["failed"].append({"function": function_name, "system": system, "error": str(e)})
                continue

            # Build description from function signature
            description = _extract_description(function_name, source, tree=tree)

            # Determine capabilities for this specific function
            func_caps = _infer_capabilities(function_name, meta["capabilities"])

            atom_meta = {
                "system": system,
                "capabilities": func_caps,
                "description": description,
                "type": "api",
                "tags": [system, meta["category"]],
                "strategy": "sandbox",
                "source": "external_import" if meta["status"] == "verified" else "framework_authored",
                "catalogue_managed": True,
                "catalogue_source_hash": hashlib.sha256(
                    source.encode("utf-8")
                ).hexdigest(),
            }

            try:
                success = registry.register_function(
                    function_name=function_name,
                    function=source,
                    metadata=atom_meta,
                )
                if success:
                    # External atoms start as verified, new ones as candidate
                    if meta["status"] == "verified" and not existing_metadata:
                        registry.update_function_metadata(function_name, {
                            "registry_stage": "verified",
                            "success_count": 1,
                        })
                    report["registered"].append({
                        "function": function_name,
                        "system": system,
                        "stage": meta["status"],
                    })
                    logger.debug("[Seed] Registered %s (%s/%s)", function_name, system, meta["status"])
                else:
                    report["failed"].append({"function": function_name, "system": system, "error": "register_function returned False"})
            except Exception as exc:
                logger.error("[Seed] Failed to register %s: %s", function_name, exc)
                report["failed"].append({"function": function_name, "system": system, "error": str(exc)})

    logger.info(
        "[Seed] Complete: %d registered, %d skipped, %d failed (of %d atoms)",
        len(report["registered"]), len(report["skipped"]),
        len(report["failed"]), report["total_atoms"],
    )
    return report


def _documented(node: ast.AST, function_name: str) -> Optional[str]:
    if (isinstance(node, ast.FunctionDef) and node.name == function_name
            and node.body and isinstance(node.body[0], ast.Expr)
            and isinstance(node.body[0].value, ast.Constant)):
        return node.body[0].value.value[:200]
    return None


def _walk_statements(tree: ast.AST):
    """ast.walk's breadth-first order, restricted to nodes that can hold a def.

    A function definition only ever sits in a statement body, so expression
    subtrees are skipped. The nodes kept keep their depth and queue order, so the
    first match is the one ast.walk would find, without visiting every node.
    """
    queue = deque([tree])
    while queue:
        node = queue.popleft()
        yield node
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.stmt, ast.excepthandler, ast.match_case)):
                queue.append(child)


def _extract_description(
    function_name: str, source: str, tree: Optional[ast.Module] = None
) -> str:
    """Extract or synthesise a description from the function source."""
    try:
        tree = tree if tree is not None else ast.parse(source)
        for node in _walk_statements(tree):
            found = _documented(node, function_name)
            if found is not None:
                return found
    except Exception:
        pass
    # Synthesise from name: "slack_send_message" → "Slack: send message"
    parts = function_name.split("_")
    if len(parts) >= 2:
        system = parts[0].title()
        action = " ".join(parts[1:])
        return f"{system}: {action}"
    return function_name


def _infer_capabilities(function_name: str, system_caps: List[str]) -> List[str]:
    """Infer which capabilities apply to this specific function based on name."""
    name_lower = function_name.lower()
    matched = []
    for cap in system_caps:
        if cap.replace("_", "") in name_lower.replace("_", ""):
            matched.append(cap)
    return matched if matched else system_caps[:2]


def print_seed_report(report: Dict[str, Any]) -> None:
    """Pretty-print a seed report to stdout."""
    print(f"\n{'='*60}")
    print(f"  ATOM SEED REPORT")
    print(f"{'='*60}")
    print(f"  Total atoms processed : {report['total_atoms']}")
    print(f"  Registered            : {len(report['registered'])}")
    print(f"  Skipped               : {len(report['skipped'])}")
    print(f"  Failed                : {len(report['failed'])}")
    print(f"{'='*60}")

    if report["registered"]:
        by_system: Dict[str, List[str]] = {}
        for r in report["registered"]:
            by_system.setdefault(r["system"], []).append(r["function"])
        print("\n  Registered by system:")
        for sys, fns in sorted(by_system.items()):
            stage = next((r["stage"] for r in report["registered"] if r["system"] == sys), "?")
            print(f"    {sys:20s} ({stage:10s}) → {len(fns)} atoms")

    if report["failed"]:
        print("\n  ⚠️  Failed:")
        for f in report["failed"]:
            print(f"    {f['function']} — {f['error']}")
    print()


if __name__ == "__main__":
    import sys
    # Allow running directly: python -m jarviscore.integrations.seed_registry
    logging.basicConfig(level=logging.INFO)
    from jarviscore.execution.code_registry import FunctionRegistry
    reg = FunctionRegistry()
    result = seed_registry(reg)
    print_seed_report(result)
    sys.exit(1 if result["failed"] else 0)
