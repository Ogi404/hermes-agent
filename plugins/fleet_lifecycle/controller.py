"""Strict plans, native Kanban events, and an intent-before-action ledger.

No side effects occur at import or registration. Backend injection is for tests;
the operator command always constructs Runtime, never a model-provided callback.
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import sqlite3
import stat
import signal
from dataclasses import dataclass


WORKFLOW = "fleet-source-review-v1"
PROGRESS = {"verify": "verification_passed", "precommit_review": "review_approved",
            "commit": "commit_created", "exact_review": "review_approved"}
FAILURE = {"admit": "admission_failed", "waiting_source": "handoff_invalid",
           "verify": "verification_failed", "precommit_review": "review_failed",
           "commit": "commit_failed", "exact_review": "review_failed",
           "request_push": "gate_failed"}
NEXT = {"verify": "precommit_review", "precommit_review": "commit",
        "commit": "exact_review", "exact_review": "request_push",
        "request_push": "awaiting_push"}


class Halt(ValueError):
    """Only fixed reason codes may leave the trusted boundary."""

    def __init__(self, code="identity_drift"):
        self.code = code
        super().__init__(code)


def require(condition, code="identity_drift"):
    if not condition:
        raise Halt(code)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True, allow_nan=False).encode()


def digest(value):
    return hashlib.sha256(value).hexdigest()


def _pairs(items):
    result = {}
    for key, value in items:
        require(key not in result, "invalid_plan")
        result[key] = value
    return result


def strict_json(raw):
    def invalid(_):
        raise Halt("invalid_plan")
    try:
        return json.loads(raw, object_pairs_hook=_pairs, parse_constant=invalid)
    except (ValueError, UnicodeError, RecursionError, TypeError):
        raise Halt("invalid_plan") from None


def fields(value, keys):
    require(isinstance(value, dict) and set(value) == set(keys.split()), "invalid_plan")


def token(value, pattern, limit=256):
    require(isinstance(value, str) and len(value) <= limit
            and re.fullmatch(pattern, value) is not None, "invalid_plan")


def sha(value, size=64):
    token(value, "[0-9a-f]{" + str(size) + "}", size)


def absolute(value):
    token(value, r"/[^\x00-\x1f,:]*", 2048)
    require(str(Path(value)) == value and ".." not in Path(value).parts, "invalid_plan")


def deployment_asset(plan, value):
    absolute(value)
    # Read-only capability probes have no task workspace. Plan.validate requires
    # that field before lane dispatch, so admission cannot use this exemption.
    if "workspace" not in plan:
        return
    absolute(plan["workspace"])
    require(not Path(value).is_relative_to(plan["workspace"]), "invalid_plan")


def relative(value):
    token(value, r"[A-Za-z0-9_][A-Za-z0-9_./-]*", 240)
    parts = PurePosixPath(value).parts
    require(str(PurePosixPath(value)) == value and not any(
        p in {".", "..", ".git", ".hermes"} for p in parts), "invalid_plan")


PROJECT_SOURCE_SUFFIXES = (".py", ".ts", ".tsx", ".js", ".mjs", ".cjs", ".json")
PROJECT_TEST_RE = re.compile(r"^(?:tests/[\w./-]+[.]py|[\w./-]*[\w][.](?:test|spec)[.][cm]?[jt]sx?)$")


def verification_lane(p):
    """Resolve the trusted verification lane; default is the Python test env."""
    spec = p.get("verification")
    if spec is None:
        return "python_testenv"
    require(p.get("schema", 1) == 2 and p["mutation"] is None, "invalid_plan")
    if spec.get("lane") == "python_project":
        from plugins.fleet_lifecycle.project_python import validate_contract
        validate_contract(spec)
        return "python_project"
    fields({k: v for k, v in spec.items() if k not in {"preview", "browser_tests"}},
           "lane runner runner_sha256 image commands manifest_files registry_host networked_phase")
    require(spec["lane"] == "fleet_project_exec", "invalid_plan")
    deployment_asset(p, spec["runner"])
    sha(spec["runner_sha256"])
    token(spec["image"], r"sha256:[0-9a-f]{64}", 71)
    require(isinstance(spec["commands"], list) and 1 <= len(spec["commands"]) <= 6, "invalid_plan")
    for command in spec["commands"]:
        require(isinstance(command, str)
                and re.fullmatch(r"npm run [a-z0-9][a-z0-9:_-]{0,63}", command) is not None, "invalid_plan")
    require(isinstance(spec["manifest_files"], list) and 1 <= len(spec["manifest_files"]) <= 8, "invalid_plan")
    for item in spec["manifest_files"]:
        relative(item)
    require(spec["manifest_files"] == sorted(set(spec["manifest_files"])), "invalid_plan")
    require({"package.json", "package-lock.json"} <= set(spec["manifest_files"]), "invalid_plan")
    token(spec["registry_host"], r"[A-Za-z0-9][A-Za-z0-9.-]{1,80}")
    require(spec["networked_phase"] == "dependency-acquisition", "invalid_plan")
    require(not ('preview' in spec and 'browser_tests' in spec), 'invalid_plan')
    if "preview" in spec:
        preview_contract(p, spec["preview"])
    if 'browser_tests' in spec:
        from plugins.fleet_lifecycle.project_browser import validate_contract
        validate_contract(p, spec['browser_tests'])
    return "fleet_project_exec"


def preview_contract(plan, spec):
    fields(spec, "kind runner runner_sha256 script script_sha256 image build_root baseline baseline_sha256 expected_background_rgb")
    require(spec["kind"] == "next_home_navigation", "invalid_plan")
    require("npm run build" in plan["verification"]["commands"]
            and isinstance(plan["candidate_paths"], list)
            and "src/app/page.tsx" in plan["candidate_paths"], "invalid_plan")
    for key in ("runner", "script", "build_root", "baseline"):
        deployment_asset(plan, spec[key])
    for key in ("runner_sha256", "script_sha256", "baseline_sha256"):
        sha(spec[key])
    token(spec["image"], r"sha256:[0-9a-f]{64}", 71)
    resources = plan.get("resources")
    require(isinstance(resources, dict)
            and all(type(resources.get(k)) is int for k in ("memory_mb", "pids", "scratch_mb"))
            and resources["memory_mb"] >= 5120 and resources["pids"] >= 256
            and resources["scratch_mb"] >= 544, "invalid_plan")
    from plugins.fleet_lifecycle.navigation_preview import PreviewError, background_expectations
    try:
        background_expectations(spec["expected_background_rgb"])
    except PreviewError:
        raise Halt("invalid_plan") from None


def implementation_changes(p):
    require(p["mutation"] is None, "invalid_plan")
    lane = verification_lane(p)
    suffixes = PROJECT_SOURCE_SUFFIXES if lane == "fleet_project_exec" else (".py",)
    paths = p["candidate_paths"]
    require(isinstance(paths, list) and 0 < len(paths) <= 24, "invalid_plan")
    for path in paths:
        relative(path)
        require(path.endswith(suffixes) and not path.endswith("conftest.py")
                and not path.startswith(("scripts/", "plugins/fleet_lifecycle/")), "invalid_plan")
    require(paths == sorted(set(paths)), "invalid_plan")
    changes = p["changes"]
    require(isinstance(changes, list) and len(changes) == len(paths), "invalid_plan")
    for path, change in zip(paths, changes):
        fields(change, "path base_sha256")
        require(change["path"] == path, "invalid_plan")
        if change["base_sha256"] is not None:
            sha(change["base_sha256"])
    return changes


def safe_path(path, *, directory=False, private=False):
    path = Path(path)
    require(path.is_absolute())
    for parent in [*reversed(path.parents), path]:
        info = parent.lstat()
        require(not stat.S_ISLNK(info.st_mode))
        if private:
            require(info.st_uid in {0, os.getuid()})
            require(not info.st_mode & 0o022 or bool(info.st_mode & stat.S_ISVTX))
    info = path.lstat()
    require(stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode))
    if private:
        require(info.st_uid == os.getuid() and not info.st_mode & 0o077)
    return path


def read_regular(path, limit=2 * 1024 * 1024, *, owner_uid=None, forbidden_mode=0):
    path = safe_path(Path(path))
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_size <= limit)
        require(owner_uid is None or info.st_uid == owner_uid)
        require(not info.st_mode & forbidden_mode)
        data = os.read(fd, limit + 1)
        require(len(data) <= limit and len(data) == info.st_size)
        return data
    finally:
        os.close(fd)


def sha256_regular(path):
    """Stream large native binaries without widening the text-file read limits."""
    limit = 512 * 1024 * 1024
    path = safe_path(Path(path))
    # A regular path can be replaced by a FIFO before open; never wait for a writer.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and 0 <= info.st_size <= limit)
        result = hashlib.sha256()
        total = 0
        while total < info.st_size:
            chunk = os.read(fd, min(1024 * 1024, info.st_size - total))
            require(bool(chunk))
            total += len(chunk)
            require(total <= info.st_size and total <= limit)
            result.update(chunk)
        require(total == info.st_size)
        final = os.fstat(fd)
        # atime may change from our reads; content/identity metadata must not.
        require((final.st_dev, final.st_ino, final.st_size, final.st_mtime_ns, final.st_ctime_ns)
                == (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns))
        return result.hexdigest()
    finally:
        os.close(fd)


@dataclass(frozen=True)
class Plan:
    data: dict
    digest: str

    @classmethod
    def load(cls, path):
        try:
            data = strict_json(read_regular(Path(path), 128 * 1024))
            cls.validate(data)
            return cls(data, digest(canonical(data)))
        except (OSError, Halt, TypeError, OverflowError):
            raise Halt("invalid_plan") from None

    @staticmethod
    def validate(p):
        require(isinstance(p, dict) and type(p.get("schema")) is int
                and p["schema"] in {1, 2}, "invalid_plan")
        keys = "schema board database task_id project_id workspace branch base contract_hash core source_sha candidate_paths test_files mutation resources profiles native state_root slack gate context commit"
        if "verification" in p:
            require(p["schema"] == 2 and isinstance(p["verification"], dict), "invalid_plan")
        if "brief_sha256" in p:
            require(p["schema"] == 2, "invalid_plan")
            sha(p["brief_sha256"])
        if "verification_profile" in p:
            require(p["schema"] == 2, "invalid_plan")
            token(p["verification_profile"], r"[a-z][a-z0-9_-]{0,63}")
        fields({key: value for key, value in p.items()
                if key not in {"verification", "brief_sha256", "verification_profile"}},
                keys + (" changes" if p["schema"] == 2 else ""))
        if "verification_profile" in p:
            require(bool(p["test_files"]), "verification_tests_required")
        lane = verification_lane(p)
        for key in ("database", "workspace", "core", "state_root"):
            absolute(p[key])
        token(p["board"], r"[a-z0-9][a-z0-9_-]{0,79}")
        token(p["task_id"], r"t_[0-9a-f]{8}")
        token(p["project_id"], r"[A-Za-z0-9_-]{1,100}")
        token(p["branch"], r"[A-Za-z0-9][A-Za-z0-9_/-]{1,160}")
        sha(p["base"], 40); sha(p["source_sha"], 40); sha(p["contract_hash"])
        for key in ("candidate_paths", "test_files"):
            minimum = 0 if key == "test_files" and lane == "fleet_project_exec" else 1
            require(isinstance(p[key], list) and minimum <= len(p[key]) <= 24, "invalid_plan")
            require(p[key] == sorted(set(p[key])), "invalid_plan")
            for item in p[key]:
                relative(item)
                require(not item.startswith(("scripts/", "plugins/fleet_lifecycle/"))
                        and not item.endswith("conftest.py"), "invalid_plan")
        for item in p["test_files"]:
            if lane == "fleet_project_exec":
                require(PROJECT_TEST_RE.fullmatch(item) is not None, "invalid_plan")
            else:
                require(re.fullmatch(r"tests/(?:[A-Za-z0-9_-]+/)*test_[A-Za-z0-9_]+[.]py", item), "invalid_plan")
        if p["schema"] == 2:
            implementation_changes(p)
        else:
            m = p["mutation"]
            fields(m, "path base_sha256 mutant_sha256 before after before_sha256 after_sha256 test_file test_name")
            sha(m["base_sha256"]); sha(m["mutant_sha256"])
            relative(m["path"])
            require(p["candidate_paths"] == p["test_files"] and len(p["test_files"]) == 1
                    and m["path"] not in p["candidate_paths"] and not m["path"].startswith("tests/")
                    and m["test_file"] in p["test_files"], "invalid_plan")
            token(m["test_name"], r"test_[A-Za-z0-9_]+", 160)
            for key in ("before", "after"):
                require(isinstance(m[key], str) and 0 < len(m[key].encode()) <= 8192, "invalid_plan")
                sha(m[key + "_sha256"])
                require(digest(m[key].encode()) == m[key + "_sha256"], "invalid_plan")
            require(m["before"] != m["after"], "invalid_plan")
        r = p["resources"]
        fields(r, "image seconds cpus memory_mb pids scratch_mb")
        token(r["image"], r"sha256:[0-9a-f]{64}", 71)
        for key, high in (("seconds", 900), ("cpus", 4), ("memory_mb", 8192), ("pids", 256), ("scratch_mb", 4096)):
            require(type(r[key]) is int and 1 <= r[key] <= high, "invalid_plan")
        require(r["memory_mb"] >= 256 and r["scratch_mb"] >= 64, "invalid_plan")
        fields(p["profiles"], "director builder reviewer")
        for role, profile in p["profiles"].items():
            fields(profile, "name home config_sha256")
            token(profile["name"], r"[a-z][a-z0-9_-]{0,63}")
            require(profile["name"] != "default", "invalid_plan")
            absolute(profile["home"]); sha(profile["config_sha256"])
        require(len({v["home"] for v in p["profiles"].values()}) == 3
                and len({v["name"] for v in p["profiles"].values()}) == 3, "invalid_plan")
        require(p["state_root"] == str(Path(p["profiles"]["director"]["home"]) / "fleet-lifecycle"), "invalid_plan")
        require(not Path(p["state_root"]).is_relative_to(p["workspace"]), "invalid_plan")
        n = p["native"]
        fields(n, "launcher_entry launcher launcher_sha256 runtime_command_sha256 client client_sha256 binary_entry binary binary_sha256 tools_root model provider")
        for key in ("launcher_entry", "launcher", "client", "binary_entry", "binary", "tools_root"):
            absolute(n[key])
        for key in ("launcher_sha256", "runtime_command_sha256", "client_sha256", "binary_sha256"):
            sha(n[key])
        require(Path(n["client"]).is_relative_to(p["profiles"]["reviewer"]["home"]), "invalid_plan")
        require(n["provider"] == "fleet-claude-cli" and n["model"] == "claude-sonnet-5", "invalid_plan")
        fields(p["slack"], "profile channel thread team")
        require(p["slack"]["profile"] == "default"
                or p["slack"]["profile"] == p["profiles"]["director"]["name"], "invalid_plan")
        token(p["slack"]["channel"], r"C[A-Z0-9]{1,40}")
        token(p["slack"]["team"], r"T[A-Z0-9]{1,40}")
        token(p["slack"]["thread"], r"(?:[0-9]{10}[.][0-9]{6})?")
        g = p["gate"]
        fields(g, "task_id stage source_sha actor")
        token(g["task_id"], r"t_[0-9a-f]{8}")
        require(g["task_id"] != p["task_id"] and g["stage"] in {"push", "ready", "merge"}
                and g["source_sha"] == p["source_sha"], "invalid_plan")
        token(g["actor"], r"U[A-Z0-9]{1,40}")
        require(isinstance(p["context"], list) and 0 < len(p["context"]) <= 12, "invalid_plan")
        for entry in p["context"]:
            fields(entry, "path functions"); relative(entry["path"])
            require(isinstance(entry["functions"], list), "invalid_plan")
        c = p["commit"]
        fields(c, "name email message")
        token(c["name"], r"[A-Za-z][A-Za-z0-9 ._-]{0,63}")
        token(c["email"], r"[A-Za-z0-9_.+-]+@[A-Za-z0-9.-]+", 128)
        token(c["message"], r"[A-Za-z0-9][A-Za-z0-9 ()_:,./-]{0,159}")


class Ledger:
    """One interprocess lock and FULL-synchronous SQLite ledger per operator home."""

    def __init__(self, root):
        self.root = Path(root)
        self.lock = self.conn = None

    def __enter__(self):
        if not self.root.exists():
            safe_path(self.root.parent, directory=True)
            self.root.mkdir(mode=0o700)
        safe_path(self.root, directory=True, private=True)
        self.lock = os.open(self.root / "lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(self.lock); self.lock = None
            return None
        path = self.root / "ledger.sqlite3"
        if not path.exists():
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
            os.close(fd)
        safe_path(path, private=True)
        self.conn = sqlite3.connect(path)
        self.conn.execute("PRAGMA synchronous=FULL")
        self.conn.execute("CREATE TABLE IF NOT EXISTS plans (hash TEXT PRIMARY KEY, state TEXT NOT NULL)")
        self.conn.execute("CREATE TABLE IF NOT EXISTS authorizations (board TEXT, event INTEGER, plan TEXT, PRIMARY KEY(board,event))")
        self.conn.commit()
        return self

    def __exit__(self, *exc):
        if self.conn:
            self.conn.close()
        if self.lock is not None:
            os.close(self.lock)

    def load(self, key):
        row = self.conn.execute("SELECT state FROM plans WHERE hash=?", (key,)).fetchone()
        return strict_json(row[0]) if row else None

    def save(self, key, value):
        with self.conn:
            self.conn.execute("INSERT INTO plans VALUES (?,?) ON CONFLICT(hash) DO UPDATE SET state=excluded.state",
                              (key, canonical(value).decode()))


class Native:
    def __init__(self, plan):
        self.plan = plan
        self.p = plan.data

    @contextlib.contextmanager
    def connect(self, writable=False):
        from hermes_cli import kanban_db as kb
        path = safe_path(Path(self.p["database"]))
        require(kb.kanban_db_path(board=self.p["board"]) == path)
        conn = sqlite3.connect(path.as_uri() + ("?mode=rw" if writable else "?mode=ro"), uri=True, timeout=2)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()

    @staticmethod
    def approval_tests(plan):
        p = plan.data
        return "fleet-plan={} source={} task={} contract={}".format(plan.digest, p["gate"]["source_sha"], p["task_id"], p["contract_hash"])

    @staticmethod
    def approval(conn, plan):
        from hermes_cli.kanban_human_gate import latest_gate
        g = plan.data["gate"]
        current = latest_gate(conn, g["task_id"], g["stage"])
        require(current is not None, "approval_invalid")
        request, decision = current["request"], current["decision"]
        request_id = current["request_event_id"]
        require(request.get("sha") == g["source_sha"]
                and request.get("tests") == Native.approval_tests(plan)
                and request.get("reviewer_verdict") == "APPROVE"
                and isinstance(decision, dict), "approval_invalid")
        require(decision.get("request_event_id") == request_id
                and decision.get("sha") == g["source_sha"] and decision.get("stage") == g["stage"]
                and decision.get("decision") == "approve" and decision.get("platform") == "slack"
                and decision.get("actor") == g["actor"], "approval_invalid")
        return request_id

    @staticmethod
    def frozen(row):
        keys = ("body", "title", "project_id", "workspace_kind", "workspace_path", "branch_name",
                "created_by", "idempotency_key", "model_override", "provider_override")
        return digest(canonical({key: row[key] for key in keys}))

    def no_workers(self, conn):
        from hermes_cli import kanban_db as kb
        from hermes_cli.kanban_db_dispatch import _worker_alive
        for run in conn.execute("SELECT * FROM task_runs WHERE task_id=?", (self.p["task_id"],)):
            require(run["ended_at"] is not None, "handoff_invalid")
            if run["worker_pid"] is not None:
                require((run["claim_lock"] or "").startswith(kb._host_prefix()), "handoff_invalid")
                require(not _worker_alive(run["worker_pid"], run["worker_started_at"]), "handoff_invalid")

    def scope_description(self, *, markdown=False):
        implementation = self.p.get("schema", 1) == 2
        keys = ("base", "candidate_paths", "test_files", "changes" if implementation else "mutation")
        prefix = "fleet-lifecycle-implementation-v1" if implementation else "fleet-lifecycle-test-only-v1"
        description = canonical({key: self.p[key] for key in keys}).decode()
        if markdown:
            return prefix + "\n\n```json\n" + description + "\n```"
        return prefix + " " + description

    def scope_matches(self, description):
        if "brief_sha256" not in self.p:
            return description in (self.scope_description(), self.scope_description(markdown=True))
        if not isinstance(description, str) or not description.strip():
            return False
        try:
            raw = description.encode("utf-8")
        except UnicodeError:
            return False
        return len(raw) <= 64 * 1024 and digest(raw) == self.p["brief_sha256"]

    def subscription(self, conn):
        from hermes_cli.kanban_db_notify import list_notify_subs
        route = self.p["slack"]
        rows = [s for s in list_notify_subs(conn, self.p["task_id"])
                if s["platform"] == "slack" and s["chat_id"] == route["channel"]
                and (s.get("thread_id") or "") == route["thread"]
                and s.get("notifier_profile") == route["profile"] and s.get("delivery_mode") == "notify"
                and (s.get("delivery_metadata") or {}).get("slack_team_id") == route["team"]]
        require(len(rows) == 1)
        return rows[0]

    def task(self, conn, admitted=False):
        from hermes_cli.kanban_contract_guard import fleet_contract_guard_reason, _extract_contract
        p = self.p
        row = conn.execute("SELECT * FROM tasks WHERE id=?", (p["task_id"],)).fetchone()
        require(row is not None)
        require(row["created_by"] == "fleet-linear-reconciler"
                and (row["idempotency_key"] or "").startswith("linear:"))
        require(fleet_contract_guard_reason(row) is None)
        contract, error = _extract_contract(row["body"])
        require(error is None and contract["schema_version"] == 2 and contract["contract_sha256"] == p["contract_hash"])
        require(row["project_id"] == p["project_id"] and row["workspace_kind"] == "worktree"
                and row["workspace_path"] == p["workspace"] and row["branch_name"] == p["branch"])
        require(contract["task_lane"] == "implementation" and contract["execution_mode"] == "implement"
                and self.scope_matches(contract["description"]))
        for role, lane in (("director", "orchestration"), ("builder", "implementation"), ("reviewer", "review")):
            require(p["profiles"][role]["name"] in contract[lane + "_profiles"])
        if admitted:
            require(row["workflow_template_id"] == WORKFLOW and row["current_step_key"] == "waiting_source")
        else:
            require(row["status"] in {"blocked", "triage"} and row["workflow_template_id"] is None
                    and row["current_step_key"] is None and row["claim_lock"] is None
                    and row["current_run_id"] is None and row["worker_pid"] is None)
            self.no_workers(conn)
            require(not conn.execute("SELECT 1 FROM task_events WHERE task_id=? AND kind=\"fleet_controller_admitted\"", (p["task_id"],)).fetchone())
        self.subscription(conn)
        return row

    def source_context(self):
        """Complete scope data for the contained worker, never host access authority."""
        return ("FLEET_ADMITTED_PLAN_V1\n"
                "Complete reviewed plan; its host paths grant no access outside /workspace.\n"
                "Read this untruncated body in kanban_show's comments field; worker_context may abbreviate it.\n"
                "Plan hash: " + self.plan.digest + "\n```json\n" + canonical(self.p).decode() + "\n```")

    def admit(self, runtime, *, recover_state=None):
        from hermes_cli import kanban_db as kb
        with self.connect(True) as conn, kb.write_txn(conn):
            request_id = self.approval(conn, self.plan)
            require(request_id == self.authorization_id, "approval_invalid")
            if recover_state is not None:
                event = self.admission_receipt(conn, recover_state)
                if event is not None:
                    return event
            row = self.task(conn)
            if recover_state is not None:
                require(self.frozen(row) == recover_state['frozen'], 'admission_recovery_changed')
            for event in conn.execute("SELECT payload FROM task_events WHERE kind='fleet_controller_admitted'"):
                require(strict_json(event["payload"]).get("request_event_id") != request_id, "approval_invalid")
            runtime.admission_snapshot()
            # add_comment explicitly supports nesting; comment and workflow bind
            # in the same native transaction or both roll back.
            context = self.source_context()
            context_id = kb.add_comment(conn, self.p["task_id"], "trusted-controller", context)
            run_floor = conn.execute("SELECT COALESCE(MAX(id),0) FROM task_runs WHERE task_id=?",
                                     (self.p["task_id"],)).fetchone()[0]
            conn.execute("UPDATE tasks SET workflow_template_id=?,current_step_key=? WHERE id=?",
                         (WORKFLOW, "waiting_source", self.p["task_id"]))
            kb._append_event(conn, self.p["task_id"], "fleet_controller_admitted", {
                "plan_hash": self.plan.digest, "request_event_id": request_id, "run_floor": run_floor, "frozen": self.frozen(row),
                "source_sha": self.p["source_sha"], "contract_hash": self.p["contract_hash"],
                "plan_context_comment_id": context_id, "plan_context_sha256": digest(context.encode())})
            return int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])

    def admission_receipt(self, conn, state):
        """Observe exact committed admission metadata under the owning private intent."""
        require(state['stage'] == 'admit' and state['intent'] == 'admit'
                and state['authorization_event'] == self.authorization_id,
                'admission_recovery_changed')
        prior = conn.execute('SELECT id,task_id,payload FROM task_events WHERE kind=? AND '
                             '(task_id=? OR json_extract(payload,\'$.request_event_id\')=?)',
                             ('fleet_controller_admitted', self.p['task_id'], self.authorization_id)).fetchall()
        if not prior:
            return None
        require(len(prior) == 1 and prior[0]['task_id'] == self.p['task_id'], 'admission_recovery_changed')
        row = self.task(conn, True)
        require(self.frozen(row) == state['frozen'] and row['status'] in {'blocked', 'triage'}
                and all(row[key] is None for key in ('claim_lock', 'current_run_id', 'worker_pid')),
                'admission_recovery_changed')
        self.no_workers(conn)
        payload = strict_json(prior[0]['payload'])
        fields(payload, 'plan_hash request_event_id run_floor frozen source_sha contract_hash '
                        'plan_context_comment_id plan_context_sha256')
        floor = conn.execute('SELECT COALESCE(MAX(id),0) FROM task_runs WHERE task_id=?',
                             (self.p['task_id'],)).fetchone()[0]
        require(type(payload['run_floor']) is int and payload['run_floor'] == floor
                and type(payload['plan_context_comment_id']) is int and payload['plan_context_comment_id'] > 0,
                'admission_recovery_changed')
        context = self.source_context()
        expected = {'plan_hash': self.plan.digest, 'request_event_id': self.authorization_id,
                    'run_floor': floor, 'frozen': state['frozen'], 'source_sha': self.p['source_sha'],
                    'contract_hash': self.p['contract_hash'],
                    'plan_context_comment_id': payload['plan_context_comment_id'],
                    'plan_context_sha256': digest(context.encode())}
        comment = conn.execute('SELECT task_id,author,body FROM task_comments WHERE id=?',
                               (payload['plan_context_comment_id'],)).fetchone()
        require(payload == expected and comment is not None and comment['task_id'] == self.p['task_id']
                and comment['author'] == 'trusted-controller' and comment['body'] == context.strip(),
                'admission_recovery_changed')
        return prior[0]['id']

    def handoff(self, state):
        with self.connect() as conn:
            row = self.task(conn, True)
            require(self.frozen(row) == state["frozen"], "handoff_invalid")
            if row["status"] in {"blocked", "triage", "running", "ready", "todo"}:
                return None
            require(row["status"] == "review" and row["claim_lock"] is None
                    and row["worker_pid"] is None and row["current_run_id"] is None, "handoff_invalid")
            events = conn.execute("SELECT * FROM task_events WHERE task_id=? AND kind=\"review_requested\" AND id>? ORDER BY id",
                                  (self.p["task_id"], state["admission_event"])).fetchall()
            require(len(events) == 1, "handoff_invalid")
            ev = events[0]
            run = conn.execute("SELECT * FROM task_runs WHERE id=? AND task_id=?", (ev["run_id"], self.p["task_id"])).fetchone()
            admission = conn.execute("SELECT payload FROM task_events WHERE id=? AND task_id=? AND kind='fleet_controller_admitted'",
                                     (state["admission_event"], self.p["task_id"])).fetchone()
            require(admission is not None, "handoff_invalid")
            evidence = strict_json(admission["payload"])
            require(evidence["plan_hash"] == self.plan.digest and evidence["frozen"] == state["frozen"], "handoff_invalid")
            require(run is not None and run["id"] > evidence["run_floor"] and run["status"] == "review" and run["profile"] == self.p["profiles"]["builder"]["name"]
                    and run["outcome"] == "review_requested" and run["ended_at"] is not None
                    and run["ended_at"] >= run["started_at"] and run["claim_lock"]
                    and run["step_key"] == "waiting_source", "handoff_invalid")
            self.no_workers(conn)
            payload = strict_json(ev["payload"])
            require(payload.get("implementer") == run["profile"]
                    and payload.get("reviewer") == self.p["profiles"]["reviewer"]["name"], "handoff_invalid")
            return {"event_id": ev["id"], "run_id": run["id"]}

    def stable(self, state):
        require(self.handoff(state) == state["handoff"])

    def emit_on(self, conn, kind, phase, reason, run_id=None, exact=None):
        from hermes_cli import kanban_db as kb
        require(kind in {"fleet_controller_progress", "fleet_controller_failed"})
        allowed = {FAILURE.get(phase), "identity_drift", "interrupted_action", "review_rejected"}
        require(phase in FAILURE and (reason == PROGRESS.get(phase) if kind.endswith("progress") else reason in allowed))
        payload = {"phase": phase, "reason_code": reason, "plan_hash": self.plan.digest}
        sha(self.plan.digest)
        if exact is not None:
            sha(exact, 40); payload["sha"] = exact
        with kb.write_txn(conn):
            for row in conn.execute("SELECT id,payload FROM task_events WHERE task_id=? AND kind=?", (self.p["task_id"], kind)):
                prior = strict_json(row["payload"])
                if prior.get("plan_hash") == self.plan.digest and prior.get("phase") == phase:
                    require(prior == payload)
                    return row["id"]
            kb._append_event(conn, self.p["task_id"], kind, payload, run_id=run_id)
            return int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])

    def emit(self, event, state):
        with self.connect(True) as conn:
            return self.emit_on(conn, *event, run_id=(state.get("handoff") or {}).get("run_id"),
                                exact=state.get("head"))

    def push_receipt(self, state):
        """Read an exact existing request; never create or supersede a gate."""
        from hermes_cli.kanban_human_gate import latest_gate
        self.stable(state)
        proof = digest(canonical(state['verification']))
        tests = 'fleet-plan={} receipts={} contract={}'.format(self.plan.digest, proof, self.p['contract_hash'])
        expected = {'stage':'push', 'sha':state['head'], 'pr_url':'', 'tests':tests,
                    'reviewer_verdict':'APPROVE', 'requested_by':self.p['profiles']['director']['name']}
        with self.connect() as conn:
            gate = latest_gate(conn, self.p['task_id'], 'push')
            require(gate is not None, 'controller_effect_unconfirmed')
            matches = []
            for row in conn.execute('SELECT id,payload FROM task_events WHERE task_id=? AND kind=?',
                                    (self.p['task_id'], 'gate_requested')):
                payload = strict_json(row['payload'])
                if payload.get('stage') == 'push' and payload.get('tests') == tests:
                    matches.append(row['id'])
        observed = dict(gate['request']); observed.pop('supersedes_request_event_id', None)
        require(matches == [gate['request_event_id']] and observed == expected)
        return gate['request_event_id']

    def request_push(self, state):
        from hermes_cli.kanban_human_gate import request_gate
        self.stable(state)
        proof = digest(canonical(state["verification"]))
        tests = "fleet-plan={} receipts={} contract={}".format(self.plan.digest, proof, self.p["contract_hash"])
        with self.connect(True) as conn:
            return request_gate(conn, self.p["task_id"], stage="push", sha=state["head"], tests=tests,
                                reviewer_verdict="APPROVE", requested_by=self.p["profiles"]["director"]["name"])[0]

    def delivery(self, event_id):
        with self.connect() as conn:
            sub = self.subscription(conn)
            return "delivered" if sub.get("last_ping_event_id") == event_id else "pending"


class Controller:
    def __init__(self, plan, runtime, native=None):
        self.plan, self.runtime = plan, runtime
        self.native = native or Native(plan)

    def check(self):
        self.runtime.principal()
        self.runtime.identity()
        self.runtime.admission_snapshot()
        with self.native.connect() as conn:
            row = self.native.task(conn)
            authorization = self.native.approval(conn, self.plan)
        return row, authorization

    def flush(self, ledger, state):
        for event in list(state.get("outbox", [])):
            event_id = self.native.emit(event, state)
            state.setdefault("events", []).append(event_id)
            state["outbox"].remove(event)
            ledger.save(self.plan.digest, state)

    def halt(self, ledger, state, phase, reason):
        if state.get("owned"):
            self.runtime.cleanup(state)
        state["stage"], state["intent"], state["reason_code"] = "halted", None, reason
        state.setdefault("outbox", []).append(["fleet_controller_failed", phase, reason])
        ledger.save(self.plan.digest, state)
        self.flush(ledger, state)
        return state

    def admit(self):
        self.runtime.principal()
        with Ledger(self.plan.data["state_root"]) as ledger:
            if ledger is None:
                return {"stage": "overlap"}
            existing = ledger.load(self.plan.digest)
            if existing:
                return self._recover(ledger, existing)
            row, authorization = self.check()
            board = self.plan.data.get("database", "unit-fixture")
            require(not ledger.conn.execute("SELECT 1 FROM authorizations WHERE board=? AND event=?",
                                            (board, authorization)).fetchone(), "approval_invalid")
            state = {"stage": "admit", "intent": "admit", "attempts": [], "outbox": [],
                     "authorization_event": authorization}
            if row is not None:
                state["frozen"] = Native.frozen(row)
            with ledger.conn:
                ledger.conn.execute("INSERT INTO authorizations VALUES (?,?,?)", (board, authorization, self.plan.digest))
                ledger.conn.execute("INSERT INTO plans VALUES (?,?)", (self.plan.digest, canonical(state).decode()))
            self.native.authorization_id = authorization
            try:
                self.runtime.identity()
                state["admission_event"] = self.native.admit(self.runtime)
                state.update(stage="waiting_source", intent=None)
                ledger.save(self.plan.digest, state)
                return state
            except Exception as exc:
                if isinstance(exc, Halt) and exc.code == 'interrupted_action':
                    raise
                return self.halt(ledger, state, "admit", "admission_failed")

    def _recover(self, ledger, state):
        if (state.get('stage') == 'admit' and state.get('intent') == 'admit'
                and type(state.get('authorization_event')) is int and isinstance(state.get('frozen'), str)):
            try:
                self.runtime.identity()
                board = self.plan.data.get('database', 'unit-fixture')
                auth = ledger.conn.execute('SELECT event FROM authorizations WHERE board=? AND plan=?',
                                           (board, self.plan.digest)).fetchone()
                require(auth is not None and auth[0] == state['authorization_event'], 'approval_invalid')
                self.native.authorization_id = state['authorization_event']
                event = self.native.admit(self.runtime, recover_state=state)
                state.update(stage='waiting_source', intent=None, admission_event=event)
                ledger.save(self.plan.digest, state)
            except Exception as exc:
                if isinstance(exc, Halt) and exc.code == 'interrupted_action':
                    raise
                return self.halt(ledger, state, 'admit', FAILURE['admit'])
        if state.get('intent') == state['stage'] and state['stage'] in NEXT:
            phase = state['stage']
            try:
                self.runtime.identity()
                self.native.stable(state)
                observed = state.get('observed_action_result')
                if observed is None:
                    require(phase in {'commit', 'request_push'}, 'controller_effect_unconfirmed')
                    observed = {'phase':phase, 'value':self.runtime.recover_action(phase, state, self.native)}
                    state['observed_action_result'] = observed
                    ledger.save(self.plan.digest, state)
                fields(observed, 'phase value')
                require(observed['phase'] == phase)
                return self._finish(ledger, state, phase, observed['value'])
            except Exception as exc:
                if isinstance(exc, Halt) and exc.code == 'interrupted_action':
                    raise
                reason = 'identity_drift' if isinstance(exc, Halt) and exc.code == 'identity_drift' else 'interrupted_action'
                return self.halt(ledger, state, phase, reason)
        if state.get("intent"):
            self.runtime.cleanup(state)
            return self.halt(ledger, state, state["intent"], "interrupted_action")
        if state["stage"] not in {"halted", "awaiting_push"}:
            try:
                self.runtime.identity()
                with self.native.connect() as conn:
                    row = self.native.task(conn, True)
                    if row is not None:
                        require(Native.frozen(row) == state["frozen"])
            except Exception:
                return self.halt(ledger, state, state["stage"], "identity_drift")
        self.flush(ledger, state)
        return state

    def _finish(self, ledger, state, phase, result):
        self.runtime.identity()
        self.native.stable(state)
        self.runtime.unchanged(state, result if phase == "commit" else None)
        if phase == "verify":
            state["verification"] = result
        elif phase == "commit":
            state["head"] = result
        elif phase == "request_push":
            state["gate_event"] = result
        else:
            state[phase] = result
        state.update(stage=NEXT[phase], intent=None)
        state.pop('observed_action_result', None)
        if phase in PROGRESS:
            state["outbox"].append(["fleet_controller_progress", phase, PROGRESS[phase]])
        ledger.save(self.plan.digest, state)
        self.flush(ledger, state)
        return state

    def tick(self):
        self.runtime.principal()
        with Ledger(self.plan.data["state_root"]) as ledger:
            if ledger is None:
                return {"stage": "overlap"}
            state = ledger.load(self.plan.digest)
            require(state is not None, "not_admitted")
            recovering_phase = state.get('intent') == state['stage'] and state['stage'] in NEXT
            self._recover(ledger, state)
            if recovering_phase:
                return state
            phase = state["stage"]
            if phase in {"halted", "awaiting_push"}:
                return state
            try:
                self.runtime.identity()
                if phase == "waiting_source":
                    handoff = self.native.handoff(state)
                    if handoff is None:
                        return state
                    state["handoff"] = handoff
                    state["snapshot"] = self.runtime.snapshot()
                    self.native.stable(state)
                    state["stage"] = "verify"
                    ledger.save(self.plan.digest, state)
                    return state
                self.native.stable(state)
                self.runtime.unchanged(state)
                if phase in {"precommit_review", "exact_review"}:
                    if hasattr(self.runtime, "prepare_review"):
                        self.runtime.prepare_review(state, phase)
                    require(phase not in state["attempts"] and len(state["attempts"]) < 2)
                    state["attempts"].append(phase)
                state["intent"] = phase
                ledger.save(self.plan.digest, state)
                self.runtime.persist = lambda: ledger.save(self.plan.digest, state)
                result = self.runtime.action(phase, state, self.native)
                state['observed_action_result'] = {'phase':phase, 'value':result}
                ledger.save(self.plan.digest, state)
                return self._finish(ledger, state, phase, result)
            except Exception as exc:
                if isinstance(exc, Halt) and exc.code == 'interrupted_action':
                    raise
                reason = exc.code if isinstance(exc, Halt) and exc.code in {"identity_drift", "review_rejected"} else FAILURE[phase]
                return self.halt(ledger, state, phase, reason)


def setup_cli(parser):
    actions = parser.add_subparsers(dest="action", required=True)
    capabilities = actions.add_parser("capabilities")
    capabilities.add_argument("--project", required=True)
    capabilities.add_argument("--board", required=True)
    flow_tick = actions.add_parser("flow-tick")
    flow_tick.add_argument("--board", required=True)
    flow_tick.add_argument("--task", required=True)
    flow_worker = actions.add_parser("flow-worker")
    flow_worker.add_argument("--max-steps", type=int, choices=range(1, 9), default=4)
    for action in ("capture-brief", "reconcile-brief", "project-brief"):
        brief = actions.add_parser(action)
        brief.add_argument("--project", required=True)
        brief.add_argument("--message-ts", required=True)
        if action == "reconcile-brief":
            brief.add_argument("--issue", required=True)
    for action in ("stage-task", "plan-held-task", "start-flow"):
        stage = actions.add_parser(action)
        stage.add_argument("--board", required=True)
        stage.add_argument("--task", required=True)
        stage.add_argument("--proposal", required=True, type=Path)
    for action in ("prepare-eligibility", "publish-eligibility"):
        eligibility = actions.add_parser(action)
        eligibility.add_argument("--board", required=True)
        eligibility.add_argument("--task", required=True)
        if action == "prepare-eligibility":
            eligibility.add_argument("--proposal", required=True, type=Path)
    for name in ("hash", "check", "prepare", "admit", "tick"):
        child = actions.add_parser(name)
        child.add_argument("--plan", required=True, type=Path)
        if name == "prepare":
            child.add_argument("--proposal", required=True, type=Path)


def command(args):
    previous = signal.getsignal(signal.SIGTERM)
    def interrupted(_signum, _frame):
        raise Halt("interrupted_action")
    signal.signal(signal.SIGTERM, interrupted)
    try:
        if args.action == "capabilities":
            from plugins.fleet_lifecycle.capabilities import capabilities_command
            return capabilities_command(args)
        if args.action == "start-flow":
            from plugins.fleet_lifecycle.flow import start_command
            return start_command(args)
        if args.action == "flow-tick":
            from plugins.fleet_lifecycle.flow import tick_command
            return tick_command(args)
        if args.action == "flow-worker":
            from plugins.fleet_lifecycle.flow_worker import worker_command
            return worker_command(args)
        if args.action in ("prepare-eligibility", "publish-eligibility"):
            from plugins.fleet_lifecycle.eligibility import eligibility_command
            return eligibility_command(args)
        if args.action == "project-brief":
            from plugins.fleet_lifecycle.held_brief import project_command
            return project_command(args)
        if args.action in ("capture-brief", "reconcile-brief"):
            from plugins.fleet_lifecycle.brief import capture_command
            return capture_command(args)
        if args.action == "plan-held-task":
            from plugins.fleet_lifecycle.intake import held_scope_command
            return held_scope_command(args)
        if args.action == "stage-task":
            from plugins.fleet_lifecycle.intake import stage_command
            return stage_command(args)
        plan = Plan.load(args.plan)
        if args.action == "hash":
            print(canonical({"plan_hash": plan.digest, "approval_tests": Native.approval_tests(plan)}).decode())
            return 0
        if args.action == "prepare":
            from plugins.fleet_lifecycle.planning import prepare_command
            return prepare_command(plan, args.proposal)
        from plugins.fleet_lifecycle.runtime import Runtime
        controller = Controller(plan, Runtime(plan))
        if args.action == "check":
            controller.check()
            print("plan_valid " + plan.digest)
            return 0
        state = getattr(controller, args.action)()
        summary = {"plan_hash": plan.digest, "stage": state["stage"]}
        if state.get("gate_event"):
            summary["gate_delivery"] = controller.native.delivery(state["gate_event"])
        print(canonical(summary).decode())
        return 1 if state["stage"] == "halted" else 0
    except Exception as exc:
        print("fleet_lifecycle: " + (exc.code if isinstance(exc, Halt) else "controller_failed"))
        return 1
    finally:
        signal.signal(signal.SIGTERM, previous)
