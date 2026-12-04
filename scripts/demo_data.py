#!/usr/bin/env python3
"""Seed and verify demo configuration in a running DVBM instance, through its HTTP API.

    APP_PASSWORD=... python3 scripts/demo_data.py seed   --url http://127.0.0.1:8000
    APP_PASSWORD=... python3 scripts/demo_data.py verify --url http://127.0.0.1:8000

Python 3 standard library only. It signs in the way the web UI does (POST /api/auth/login
with APP_PASSWORD, then a bearer token) and uses the same endpoints the UI calls, so it
works against any release that has them.

What it creates: storage backends (two local filesystem ones under /local-backups, plus
S3, SFTP, FTP and rclone records pointing at *.example.test hosts with made-up
credentials), schedules, retention policies, backup jobs, one notification channel of each
type (made-up *.example.test endpoints) and non-default settings.

What it never does: run a backup, restore, retention cleanup or config backup, test a
storage or notification connection, or anything else that touches containers or the
network. Jobs that are enabled only have schedules that are disabled or fire on 29
February, so nothing runs on its own while an instance is being checked.

Use it only on a test instance: seeding changes that instance's settings.

Environment: APP_PASSWORD (required; never printed).
Use --insecure for an HTTPS instance with the self-signed certificate.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import ssl
import sys
import urllib.error
import urllib.request
import zipfile

SENTINEL = "********"
DEMO_PREFIX = "demo-"

# ---------------------------------------------------------------- demo content
# Field names listed in SECRETS are masked by the API (SENTINEL) and must come
# back unchanged from the configuration export.

RCLONE_CONFIG_TEXT = (
    "[demo-remote]\n"
    "type = s3\n"
    "provider = Other\n"
    "endpoint = https://s3.example.test\n"
    "access_key_id = DEMOACCESSKEY0002\n"
    "secret_access_key = demo-rclone-secret-not-real"
)

STORAGES = [
    {"name": "demo-local", "type": "localfs", "config": {"path": "/local-backups/demo"}},
    {"name": "demo-local-archive", "type": "localfs", "config": {"path": "/local-backups/demo-archive"}},
    {"name": "demo-s3", "type": "s3", "config": {
        "bucket": "demo-bucket", "region": "us-east-1", "endpoint_url": "https://s3.example.test",
        "access_key_id": "DEMOACCESSKEY0001", "secret_access_key": "demo-s3-secret-not-real",
        "prefix": "dvbm/demo"}},
    {"name": "demo-sftp", "type": "ftp", "config": {
        "host": "sftp.example.test", "port": 22, "username": "demo-user",
        "password": "demo-sftp-pass-not-real", "path": "/backups/dvbm", "use_sftp": True,
        "use_tls": False}},
    {"name": "demo-ftp", "type": "ftp", "config": {
        "host": "ftp.example.test", "port": 21, "username": "jsmith",
        "password": "demo-ftp-pass-not-real", "path": "/dvbm", "use_sftp": False, "use_tls": True}},
    {"name": "demo-rclone", "type": "rclone", "config": {
        "remote_name": "demo-remote", "path": "dvbm/demo", "flags": "--transfers 2"}},
]

SCHEDULES = [
    {"name": "demo-nightly", "cron": "30 2 * * *", "description": "Every night at 02:30", "enabled": True},
    {"name": "demo-weekly", "cron": "0 4 * * 0", "description": "Sundays at 04:00 (paused)", "enabled": False},
    {"name": "demo-leap-day", "cron": "0 0 29 2 *", "description": "Only on 29 February", "enabled": True},
]

RETENTIONS = [
    {"name": "demo-keep-30d", "description": "30 days, 3 to 10 backups",
     "retention_days": 30, "min_backups": 3, "max_backups": 10},
    {"name": "demo-keep-7d", "description": "One week", "retention_days": 7, "min_backups": 1, "max_backups": None},
]

# storage/schedule/retention are referenced by name. Enabled jobs only use the
# leap-day schedule, a disabled schedule, or none.
JOBS = [
    {"name": "demo-app", "label_key": "dvbm.job", "label_value": "demo-app", "storage": "demo-local",
     "schedule": "demo-leap-day", "retention": "demo-keep-30d", "enabled": True, "timeout_seconds": 1800},
    {"name": "demo-db", "label_key": "com.example.backup", "label_value": "db", "storage": "demo-s3",
     "schedule": "demo-nightly", "retention": "demo-keep-7d", "enabled": False, "timeout_seconds": None},
    {"name": "demo-media", "label_key": "dvbm.job", "label_value": "demo-media", "storage": "demo-sftp",
     "schedule": "demo-weekly", "retention": None, "enabled": True, "timeout_seconds": 600},
    {"name": "demo-manual", "label_key": "dvbm.job", "label_value": "demo-manual", "storage": "demo-rclone",
     "schedule": None, "retention": "demo-keep-7d", "enabled": True, "timeout_seconds": None},
    {"name": "demo-archive", "label_key": "dvbm.job", "label_value": "demo-archive",
     "storage": "demo-local-archive", "schedule": None, "retention": None, "enabled": False,
     "timeout_seconds": None},
    {"name": "demo-ftp-job", "label_key": "dvbm.job", "label_value": "demo-ftp-job", "storage": "demo-ftp",
     "schedule": None, "retention": None, "enabled": True, "timeout_seconds": None},
]

NOTIFICATIONS = [
    {"name": "demo-email", "type": "email", "events": ["failure", "warning"], "enabled": True, "config": {
        "smtp_host": "smtp.example.test", "smtp_port": 587, "smtp_username": "demo-user",
        "smtp_password": "demo-smtp-pass-not-real", "from_address": "dvbm@example.test",
        "to_addresses": ["alice@example.test", "jsmith@example.test"], "use_tls": True,
        "from_email": "dvbm@example.test", "to_emails": "alice@example.test, jsmith@example.test"}},
    {"name": "demo-slack", "type": "slack", "events": ["failure"], "enabled": True, "config": {
        "webhook_url": "https://hooks.example.test/slack/T000/B000/demo", "channel": "#backups"}},
    {"name": "demo-discord", "type": "discord", "events": ["failure", "warning", "success"], "enabled": False,
     "config": {"webhook_url": "https://hooks.example.test/discord/0000/demo", "username": "DVBM demo"}},
    {"name": "demo-gotify", "type": "gotify", "events": ["failure"], "enabled": True, "config": {
        "server_url": "https://gotify.example.test", "app_token": "demo-gotify-token-not-real", "priority": 8}},
    {"name": "demo-ntfy", "type": "ntfy", "events": ["warning", "failure"], "enabled": True, "config": {
        "server_url": "https://ntfy.example.test", "topic": "dvbm-demo",
        "access_token": "demo-ntfy-token-not-real"}},
    {"name": "demo-webhook", "type": "webhook", "events": ["success", "failure"], "enabled": True, "config": {
        "url": "https://webhook.example.test/dvbm", "method": "POST",
        "headers": {"X-Demo": "demo-header"}}},
]

# Non-default values for every setting the UI saves. config_backup_* ids are
# filled in by name. The automated config backup uses the leap-day schedule.
SETTINGS = {
    "timezone": "America/Chicago",
    "default_label_key": "demo.backup",
    "rclone_enabled": True,
    "rclone_binary": "/usr/bin/rclone",
    "rclone_flags": "--fast-list",
    "rclone_config_text": RCLONE_CONFIG_TEXT,
    "verify_backups": False,
    "parallel_uploads": False,
    "notify_on_success": True,
    "notify_on_warning": False,
    "notify_on_failure": True,
    "log_retention_backup_days": 45,
    "log_retention_system_days": 21,
    "syslog_enabled": False,
    "syslog_host": "syslog.example.test",
    "syslog_port": 1514,
    "syslog_protocol": "tcp",
    "syslog_facility": "local3",
    "config_backup_enabled": True,
}
SETTINGS_REFS = {
    "config_backup_storage_id": ("storages", "demo-local"),
    "config_backup_schedule_id": ("schedules", "demo-leap-day"),
    "config_backup_notification_id": ("notifications", "demo-webhook"),
    "config_backup_retention_id": ("rotations", "demo-keep-30d"),
}

SECRETS = frozenset({"secret_access_key", "password", "smtp_password", "app_token", "access_token",
                     "webhook_url", "rclone_config_text"})
# Generic webhook url and headers: masked by releases after 3.1.6, shown in full by earlier ones.
# Either is accepted so the same check runs before and after an upgrade.
MASKED_IN_LATER_RELEASES = frozenset({"url", "headers"})


# ---------------------------------------------------------------- HTTP

class Failure(Exception):
    pass


class Api:
    def __init__(self, base: str, insecure: bool = False):
        self.base = base.rstrip("/")
        self.token = None
        self.ctx = ssl._create_unverified_context() if insecure else None

    def request(self, method: str, path: str, body=None, auth=True):
        """Return (status, parsed JSON or raw bytes)."""
        headers = {"Accept": "application/json"}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        if auth and self.token:
            headers["Authorization"] = "Bearer " + self.token
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=60, context=self.ctx) as r:
                status, raw, ctype = r.status, r.read(), r.headers.get("Content-Type", "")
        except urllib.error.HTTPError as e:
            status, raw, ctype = e.code, e.read(), e.headers.get("Content-Type", "")
        if "json" in ctype:
            try:
                return status, json.loads(raw or b"null")
            except ValueError:
                pass
        return status, raw

    def ok(self, method: str, path: str, body=None, expect=(200, 201, 204)):
        status, data = self.request(method, path, body)
        if status not in expect:
            detail = data.get("detail") if isinstance(data, dict) else ""
            raise Failure(f"{method} {path}: HTTP {status} {detail}".rstrip())
        return data

    def get(self, path):
        return self.ok("GET", path)

    def login(self, password: str):
        status, data = self.request("POST", "/api/auth/login", {"password": password}, auth=False)
        if status != 200 or not isinstance(data, dict) or not data.get("token"):
            raise Failure(f"sign-in failed: HTTP {status}")
        self.token = data["token"]


def app_password() -> str:
    pw = os.environ.get("APP_PASSWORD", "")
    if not pw:
        raise Failure("set APP_PASSWORD in the environment")
    return pw


def connect(url: str, insecure: bool) -> tuple[Api, dict]:
    api = Api(url, insecure)
    status, health = api.request("GET", "/health", auth=False)
    if status != 200 or not isinstance(health, dict) or health.get("status") != "ok":
        raise Failure(f"/health: HTTP {status} {health if isinstance(health, dict) else ''}".rstrip())
    api.login(app_password())
    return api, health


def by_name(rows) -> dict:
    return {r["name"]: r for r in rows}


def ids(api: Api) -> dict:
    return {kind: {name: row["id"] for name, row in by_name(api.get(f"/api/{kind}")).items()}
            for kind in ("storages", "schedules", "rotations", "notifications", "jobs")}


# ---------------------------------------------------------------- seed

def seed(url: str, insecure: bool) -> None:
    api, health = connect(url, insecure)
    print(f"connected to DVBM {health.get('version')}")
    counts = dict(storages=0, schedules=0, retention=0, jobs=0, notifications=0, settings=0)
    skipped = 0

    def create(kind: str, label: str, rows: list, existing: dict, payload) -> None:
        nonlocal skipped
        for row in rows:
            if row["name"] in existing:
                skipped += 1
                continue
            api.ok("POST", f"/api/{kind}", payload(row), expect=(201,))
            counts[label] += 1

    known = ids(api)
    create("storages", "storages", STORAGES, known["storages"], lambda r: r)
    create("schedules", "schedules", SCHEDULES, known["schedules"], lambda r: r)
    create("rotations", "retention", RETENTIONS, known["rotations"], lambda r: r)
    create("notifications", "notifications", NOTIFICATIONS, known["notifications"], lambda r: r)

    known = ids(api)

    def job_payload(j):
        return {
            "name": j["name"], "label_key": j["label_key"], "label_value": j["label_value"],
            "storage_id": known["storages"][j["storage"]],
            "schedule_id": known["schedules"][j["schedule"]] if j["schedule"] else None,
            "retention_id": known["rotations"][j["retention"]] if j["retention"] else None,
            "enabled": j["enabled"], "timeout_seconds": j["timeout_seconds"],
        }

    create("jobs", "jobs", JOBS, known["jobs"], job_payload)

    # Settings: the UI loads the whole bundle, edits it and saves it back.
    current = api.get("/api/settings")["settings"]
    wanted = settings_wanted(known)
    if all(current.get(k) == v or (k in SECRETS and current.get(k) == SENTINEL)
           for k, v in wanted.items()):
        skipped += 1
    else:
        bundle = {**current, **wanted}
        api.ok("PUT", "/api/settings", {"settings": bundle, "overwrite_rclone_config": False})
        counts["settings"] = len(wanted)

    print("seeded: " + ", ".join(f"{v} {k}" for k, v in counts.items()))
    if skipped:
        print(f"skipped {skipped} item(s) that were already there")


def settings_wanted(known: dict) -> dict:
    wanted = dict(SETTINGS)
    for key, (kind, name) in SETTINGS_REFS.items():
        wanted[key] = known[kind].get(name)
    return wanted


# ---------------------------------------------------------------- verify

class Checker:
    def __init__(self):
        self.problems, self.checked = [], 0

    def check(self, ok: bool, what: str):
        self.checked += 1
        if not ok:
            self.problems.append(what)

    def same(self, got, want, what: str):
        self.check(got == want, f"{what}: got {got!r}, expected {want!r}")


def check_config(c: Checker, what: str, shown: dict, stored: dict, want: dict):
    """API response masks secrets; the export holds the real values."""
    for key, value in want.items():
        if key in SECRETS:
            c.same(shown.get(key), SENTINEL, f"{what}: {key} in the API response")
            # Never echo the stored secret itself.
            c.check(stored.get(key) == value, f"{what}: stored {key} differs from what was saved")
        elif key in MASKED_IN_LATER_RELEASES:
            c.check(shown.get(key) in (value, SENTINEL), f"{what}: {key} in the API response")
            c.same(stored.get(key), value, f"{what}: exported {key}")
        else:
            c.same(shown.get(key), value, f"{what}: {key}")
            c.same(stored.get(key), value, f"{what}: exported {key}")


def read_export(api: Api) -> dict:
    status, raw = api.request("GET", "/api/settings/export")
    if status != 200 or not isinstance(raw, bytes):
        raise Failure(f"configuration export: HTTP {status}")
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        return {name[:-5]: json.loads(zf.read(name)) for name in zf.namelist() if name.endswith(".json")}


def verify(url: str, insecure: bool) -> int:
    api, health = connect(url, insecure)
    c = Checker()
    n = dict(storages=0, schedules=0, retention=0, jobs=0, notifications=0, settings=0)

    # Auth: a request without a token is refused.
    anon = Api(url, insecure)
    c.same(anon.request("GET", "/api/settings")[0], 401, "GET /api/settings without a token")

    export = read_export(api)
    exp = {kind: {r["name"]: r for r in export.get(kind, [])}
           for kind in ("storage_backends", "schedules", "retention_policies", "backup_jobs",
                        "notification_channels")}

    storages = by_name(api.get("/api/storages"))
    for s in STORAGES:
        got = storages.get(s["name"])
        if got is None:
            c.check(False, f"storage {s['name']!r} is missing")
            continue
        n["storages"] += 1
        c.same(got["type"], s["type"], f"storage {s['name']}: type")
        stored = json.loads(exp["storage_backends"].get(s["name"], {}).get("config_json") or "{}")
        check_config(c, f"storage {s['name']}", got["config"], stored, s["config"])
        one = api.get(f"/api/storages/{got['id']}")
        c.same(one["config"], got["config"], f"storage {s['name']}: GET by id")

    schedules = by_name(api.get("/api/schedules"))
    for s in SCHEDULES:
        got = schedules.get(s["name"])
        if got is None:
            c.check(False, f"schedule {s['name']!r} is missing")
            continue
        n["schedules"] += 1
        for k in ("cron", "description", "enabled"):
            c.same(got[k], s[k], f"schedule {s['name']}: {k}")
        c.same(got["job_count"], sum(1 for j in JOBS if j["schedule"] == s["name"]),
               f"schedule {s['name']}: job_count")

    retentions = by_name(api.get("/api/rotations"))
    for r in RETENTIONS:
        got = retentions.get(r["name"])
        if got is None:
            c.check(False, f"retention policy {r['name']!r} is missing")
            continue
        n["retention"] += 1
        for k in ("description", "retention_days", "min_backups", "max_backups"):
            c.same(got[k], r[k], f"retention {r['name']}: {k}")
        c.same(got["job_count"], sum(1 for j in JOBS if j["retention"] == r["name"]),
               f"retention {r['name']}: job_count")

    jobs = by_name(api.get("/api/jobs"))
    for j in JOBS:
        got = jobs.get(j["name"])
        if got is None:
            c.check(False, f"job {j['name']!r} is missing")
            continue
        n["jobs"] += 1
        for k in ("label_key", "label_value", "enabled", "timeout_seconds"):
            c.same(got[k], j[k], f"job {j['name']}: {k}")
        c.same(got["label"], f"{j['label_key']}={j['label_value']}", f"job {j['name']}: label")
        for k in ("storage", "schedule", "retention"):
            c.same((got.get(k) or {}).get("name"), j[k], f"job {j['name']}: {k}")
        c.check(got["status"] != "running", f"job {j['name']}: status is running (nothing should run)")
        detail = api.get(f"/api/jobs/{got['id']}")
        c.same(detail["name"], j["name"], f"job {j['name']}: GET by id")

    notifications = by_name(api.get("/api/notifications"))
    for nt in NOTIFICATIONS:
        got = notifications.get(nt["name"])
        if got is None:
            c.check(False, f"notification {nt['name']!r} is missing")
            continue
        n["notifications"] += 1
        c.same(got["type"], nt["type"], f"notification {nt['name']}: type")
        c.same(got["events"], nt["events"], f"notification {nt['name']}: events")
        c.same(got["enabled"], nt["enabled"], f"notification {nt['name']}: enabled")
        c.same(got.get("last_triggered_at"), None, f"notification {nt['name']}: was triggered")
        stored = json.loads(exp["notification_channels"].get(nt["name"], {}).get("config_json") or "{}")
        check_config(c, f"notification {nt['name']}", got["config"], stored, nt["config"])

    known = ids(api)
    shown = api.get("/api/settings")["settings"]
    stored = export.get("settings", {})
    for key, value in settings_wanted(known).items():
        n["settings"] += 1
        if key in SECRETS:
            c.same(shown.get(key), SENTINEL, f"setting {key} in the API response")
            c.check(isinstance(stored.get(key), str) and stored[key].strip() == value.strip(),
                    f"setting {key}: stored value differs from what was saved")
        else:
            c.same(shown.get(key), value, f"setting {key}")
            c.same(stored.get(key), value, f"setting {key} (exported)")

    # The rclone config saved in Settings is on disk and readable by rclone.
    rc = api.get("/api/settings/rclone/status")
    c.same(rc.get("source"), "ui", "rclone status: source")
    c.same(rc.get("file_exists"), True, "rclone status: file_exists")
    c.check("demo-remote" in (rc.get("remotes") or []),
            f"rclone status: remotes {rc.get('remotes')!r} lack 'demo-remote' (error: {rc.get('error')!r})")

    # Nothing seeded ran: no backups recorded for demo jobs.
    records = api.get("/api/backups")
    demo_records = [r for r in records if str(r.get("job_name", "")).startswith(DEMO_PREFIX)]
    c.same(len(demo_records), 0, "backup records for demo jobs")

    for path in ("/api/dashboard", "/api/logs?limit=5", "/api/storages/rclone/remotes", "/"):
        status, _ = api.request("GET", path)
        c.same(status, 200, f"GET {path}")

    if c.problems:
        print(f"VERIFY FAILED: {len(c.problems)} problem(s) in {c.checked} checks", file=sys.stderr)
        for p in c.problems:
            print("  - " + p, file=sys.stderr)
        return 1
    print(f"verify ok on DVBM {health.get('version')}: "
          + ", ".join(f"{v} {k}" for k, v in n.items()) + f" ({c.checked} checks)")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("command", choices=("seed", "verify"))
    ap.add_argument("--url", required=True, help="for example http://127.0.0.1:8000")
    ap.add_argument("--insecure", action="store_true", help="accept a self-signed HTTPS certificate")
    args = ap.parse_args()
    try:
        if args.command == "seed":
            seed(args.url, args.insecure)
            return 0
        return verify(args.url, args.insecure)
    except Failure as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except (urllib.error.URLError, OSError) as e:
        print(f"error: can't reach {args.url}: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
