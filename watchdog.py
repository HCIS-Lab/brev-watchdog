#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["rich>=13"]
# ///
"""Brev watchdog: poll running instances, collect hardware usage over SSH
(via `brev exec`), raise an alarm through pluggable adapters when an
instance stays idle. Optional enforcement (`enforce = true`) deletes instances of
accounts over their credit budget and instances not made from the designated launchable.

Usage:
    uv run watchdog.py -c config.toml            # loop forever
    uv run watchdog.py -c config.toml --once     # single poll, then exit
    uv run watchdog.py -c config.toml --once --dry-run   # print metrics only
    uv run watchdog.py -c config.toml -o my-org          # monitor only this org (overrides `orgs`)

Reuses the existing `brev login` session; no credentials handled here.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import sqlite3
import subprocess
import sys
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from rich.console import Console, Group
from rich.live import Live
from rich.logging import RichHandler
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

log = logging.getLogger("brev-watchdog")

# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------

DEFAULTS = {
    "interval_seconds": 300,
    "orgs": [],  # empty = active org only
    "probe_seconds": 1,  # sampling window per poll; metrics are PEAKS over it
    "exec_timeout_seconds": 60,
    "ssh_key": "~/.ssh/id_ed25519",  # key authorized on instances; direct SSH used when set and target known
    # Brev API key ("bak-..."), preferred over the CLI's short-lived login token for REST calls.
    # Prefer the BREV_API_KEY env var; config.toml is gitignored but still plaintext.
    "api_key": None,
    # REST source for creator/price/billed usage. String or list; tried in order, first that serves wins.
    "api_base": ["https://brevapi2.us-west-2-prod.control-plane.brev.dev",
                 "https://brevapi.us-west-2-prod.control-plane.brev.dev"],
    "max_parallel": 4,
    "ignore": [],  # instance names never alarmed
    "idle": {
        "idle_minutes": 30,  # must stay idle this long before alarm
        "realert_minutes": 120,  # repeat alarm interval while still idle
        "cpu_percent_below": 5.0,
        "ram_percent_below": None,  # unset = not checked
        "gpu_util_percent_below": 5.0,  # max across GPUs; skipped if no GPU
        "gpu_mem_percent_below": None,
        # Needs enforce = true. Alarm = warning; still idle this many minutes after it -> instance deleted.
        "kill_after_minutes": None,  # None = never delete idle instances
    },
    "alerts": {"log": {"type": "log"}},
    # Enforcement. Nothing is deleted unless enforce = true AND not --dry-run.
    "enforce": False,
    "credits": {
        "default_max_usd": None,  # per-account lifetime budget (est. compute $); None = unlimited
        "accounts": {},  # "user@example.com" = 50.0  (overrides default_max_usd)
        "per_instance_max_usd": None,  # cap on each single instance's spend (billed/estimated); None = off
        "use_billing": True,  # fold Brev's billed usage per user (/usage) into the ledger
        "billing_since": "2020-01-01T00:00:00Z",  # start of the billed window (budget is lifetime)
        "exempt": [],  # accounts never deleted
        "state_file": "watchdog_state.json",  # persistent spend ledger (survives restarts)
    },
    # Usage history in SQLite: one row per instance per poll, plus per-account spend.
    "history": {
        "enabled": True,
        "db_file": "watchdog.db",  # relative paths resolve next to the config file
        "retention_days": 90,  # older rows are pruned; 0 = keep forever
    },
    # Daily "credits left per account" message, sent through the alert adapters.
    # Templates use str.format placeholders. Newlines: "\n" inside TOML basic strings.
    "report": {
        "enabled": False,
        "time": "09:00",  # host-local HH:MM; sent once per day (late start = sent right away)
        "channels": [],  # [alerts.<name>] to use; empty = all enabled channels
        "hide_exempt": False,  # leave credits.exempt accounts out of the report
        "low_percent": 80,  # {flag} = LOW at/above this % used, OVER at/above 100%
        # {date} {lines}
        "template": "## \N{CREDIT CARD} Nvidia Brev credits left\n-# {date}\n{lines}",
        # {account} {spent} {limit} {left} {percent_used} {flag} {bar}
        "line_template": "{flag}**{account}**\n> {bar} **{percent_used:.0f}%** \N{MIDDLE DOT} ${left:,.2f} left of ${limit:,.2f} \N{MIDDLE DOT} spent ${spent:,.2f}",
        # {account} {spent}   (accounts without a limit)
        "unlimited_line_template": "**{account}**\n> spent ${spent:,.2f} \N{MIDDLE DOT} no limit",
    },
    # Per-profile overrides, e.g. [profiles.hcis.credits] per_instance_max_usd = 50.0
    "profiles": {},
    "launchable": {
        "ids": [],  # allowed launchable id(s); empty = launchable check off
        # instance JSON keys (brev ls + REST) that may carry the launchable id; first present wins
        "fields": ["launchableId", "launchable_id", "launchable", "createdByLaunchableId", "workspaceTemplateId"],
        "grace_minutes": 10,  # do not judge instances younger than this
    },
}


def load_config(path: Path) -> dict:
    cfg = json.loads(json.dumps(DEFAULTS))  # deep copy
    if path.exists():
        user = tomllib.loads(path.read_text())
        nested = {k: user.pop(k, {}) for k in ("idle", "credits", "launchable", "report", "history")}
        cfg.update(user)
        for k, v in nested.items():
            cfg[k].update(v)
    else:
        log.warning("config %s not found, using defaults", path)
    return cfg


# --------------------------------------------------------------------------
# Brev access
# --------------------------------------------------------------------------


API_KEY_MODE = False  # True when BREV_API_KEY authenticates the brev CLI and the REST API


def load_dotenv(path: Path) -> bool:
    """Minimal .env loader (KEY=VALUE, # comments, optional quotes). Real env vars win."""
    if not path.is_file():
        return False
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        k, v = k.strip().removeprefix("export ").strip(), v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
            v = v[1:-1]
        os.environ.setdefault(k, v)
    return True


def org_flags(org: str | None) -> list[str]:
    """`-o ORG` for the brev CLI. API-key auth is scoped to the key's org and rejects --org."""
    return ["-o", org] if org and not API_KEY_MODE else []


def run(cmd: list[str], timeout: int) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


@dataclass
class Instance:
    name: str
    org: str | None
    status: str
    raw: dict = field(repr=False, default_factory=dict)

    # Optional enrichment: shown as n/a unless brev's JSON carries them.
    @property
    def machine(self) -> str:
        return str(self.raw.get("instance_type") or "?")

    @property
    def gpu(self) -> str:
        g = self.raw.get("gpu")
        return "" if g in (None, "", "-") else str(g)

    @property
    def ssh_target(self) -> tuple[str, int, str] | None:
        """(host, port, user) from REST fields; None when unknown."""
        host, port, user = self.raw.get("dns"), self.raw.get("sshPort"), self.raw.get("sshUser")
        if host and port and user:
            return str(host), int(port), str(user)
        return None

    @property
    def key(self) -> str:
        return str(self.raw.get("id") or self.name)

    @property
    def ledger_key(self) -> str:
        """Spend-ledger identity. Without an id, name alone would merge a recreated same-name
        instance into the old one's slot (max() hides the new spend), so add the creation time."""
        if self.raw.get("id"):
            return str(self.raw["id"])
        return f"{self.name}@{self.created_at.isoformat()}" if self.created_at else self.name

    @property
    def expects_gpu(self) -> bool:
        return self.raw.get("instance_kind") == "gpu" or bool(self.gpu)

    @property
    def creator(self) -> str | None:
        for k in ("created_by", "createdBy", "created_by_user", "creator", "user"):
            v = self.raw.get(k)
            if isinstance(v, dict):
                v = v.get("email") or v.get("name") or v.get("id")
            if v:
                return str(v)
        return None

    @property
    def created_at(self) -> datetime | None:
        for k in ("created_at", "createdAt", "created"):
            v = self.raw.get(k)
            if not v:
                continue
            try:
                if isinstance(v, (int, float)):
                    return datetime.fromtimestamp(v, timezone.utc)
                return datetime.fromisoformat(str(v).replace("Z", "+00:00"))
            except ValueError:
                continue
        return None

    @property
    def price_per_hour(self) -> float | None:
        """Hourly base price (USD) from the instance type info; None if unknown."""
        try:
            return float(self.raw["instanceTypeInfo"]["base_price"]["amount"])
        except (KeyError, TypeError, ValueError):
            return None

    @property
    def credits_used(self) -> float | None:
        """Estimated compute spend (USD) = hourly base price x age. Excludes storage/egress."""
        price = self.price_per_hour
        if price is None or not self.created_at:
            return None
        hours = (datetime.now(timezone.utc) - self.created_at).total_seconds() / 3600
        return price * max(hours, 0)


def resolve_org(org: str, timeout: int) -> tuple[str, str | None]:
    """Accept org name or org-ID (brev -o only takes names). Returns (name, id)."""
    p = run(["brev", "ls", "orgs", "--json", "--no-check-latest"], timeout)
    if p.returncode != 0:
        raise RuntimeError(f"brev ls orgs failed: {p.stderr.strip()}")
    for o in json.loads(p.stdout):
        if org in (o.get("id"), o.get("name")):
            return o["name"], o.get("id")
    raise RuntimeError(f"org {org} not found")


# --------------------------------------------------------------------------
# Brev REST API (read-only enrichment: creator, created time, price, balance)
# Auth: reuses the token brev CLI stores after `brev login`.
# --------------------------------------------------------------------------

CRED_FILE = Path.home() / ".brev" / "credentials.json"


class BrevAPI:
    def __init__(self, base: str | list[str], timeout: int = 20, known_users: dict[str, str] | None = None,
                 api_key: str | None = None):
        self.api_key = api_key
        self._fallback: dict[str, str] = {}  # uid -> uid for users the API will not describe
        bases = [base] if isinstance(base, str) else list(base)
        self.bases = [b.rstrip("/") for b in bases if b]
        self.timeout = timeout
        # uid -> label. Persisted by the caller, so a failed lookup reuses the last known label
        # instead of the account silently changing identity (which would split its ledger total).
        self.known_users = known_users if known_users is not None else {}

    def _token(self) -> str:
        if self.api_key:  # long-lived Brev API key ("bak-..."), sent as a Bearer token
            return self.api_key
        return json.loads(CRED_FILE.read_text())["access_token"]

    def get(self, path: str):
        """GET from the first base that serves it. Auth failures (401) refresh the CLI token once;
        404/5xx/network errors fall through to the next base (the last good base is tried first)."""
        last: Exception | None = None
        for base in list(self.bases):
            for attempt in (0, 1):
                req = urllib.request.Request(base + path, headers={"Authorization": f"Bearer {self._token()}"})
                try:
                    out = json.load(urllib.request.urlopen(req, timeout=self.timeout))
                    if base != self.bases[0]:
                        self.bases.remove(base)
                        self.bases.insert(0, base)  # stick to what works
                    return out
                except urllib.error.HTTPError as e:
                    if e.code == 401 and attempt == 0 and not self.api_key:
                        run(["brev", "ls", "orgs", "--no-check-latest"], self.timeout)  # CLI refreshes token
                        continue
                    last = e
                    break
                except (urllib.error.URLError, TimeoutError, OSError) as e:
                    last = e
                    break
        assert last is not None
        raise last

    def workspaces(self, org_id: str) -> list[dict]:
        return self.get(f"/api/organizations/{org_id}/workspaces") or []

    def balance(self, org_id: str) -> float | None:
        try:
            return float(self.get(f"/api/organizations/{org_id}/credits")["balance_usd"])
        except Exception:  # noqa: BLE001
            return None

    def usage_rows(self, org_id: str, since: str) -> list[dict]:
        """Billed usage rows (one per instance per usage type, incl. deleted instances):
        EnvID, CreatedByUserID, UsageType (compute|storage), Cost (USD string)."""
        q = urllib.parse.urlencode({"from": since, "to": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")})
        return (self.get(f"/api/organizations/{org_id}/usage?{q}") or {}).get("Usage") or []

    def billed_by_env(self, org_id: str, since: str) -> dict[tuple[str, str], float]:
        """(user label, EnvID) -> billed USD (compute + storage). Users whose label cannot be
        resolved are skipped (never booked under a raw uid, which would split an account)."""
        out: dict[tuple[str, str], float] = {}
        unresolved: set[str] = set()
        for r in self.usage_rows(org_id, since):
            uid, env = r.get("CreatedByUserID"), r.get("EnvID")
            try:
                cost = float(r.get("Cost") or 0)
            except ValueError:
                continue
            if not uid or not env:
                continue
            label = self.user_label(uid)
            if not label:
                unresolved.add(uid)
                continue
            out[(label, str(env))] = out.get((label, str(env)), 0.0) + cost
        if unresolved:
            log.warning("billed usage: %d user id(s) unresolved, their spend is not counted: %s",
                        len(unresolved), ", ".join(sorted(unresolved)))
        return out

    def user_label(self, uid: str) -> str | None:
        """Account name for a user id: email/username/name. Persisted labels are reused without a
        lookup (one request per new user, not per row). A user the API refuses to show (403/404,
        e.g. a former member) is booked under the uid itself, which is stable. Transient errors
        return the last known label, else None (skip this poll rather than split an account)."""
        if uid in self.known_users:
            return self.known_users[uid]
        if uid in self._fallback:
            return self._fallback[uid]
        try:
            u = self.get(f"/api/users/{uid}")
            label = u.get("email") or u.get("username") or u.get("name")
            if label:
                self.known_users[uid] = str(label)
                return self.known_users[uid]
        except urllib.error.HTTPError as e:
            if e.code in (403, 404):
                log.warning("user %s not visible to this API key (HTTP %s); tracking spend under the id", uid, e.code)
                self._fallback[uid] = uid
                return uid
            log.debug("user lookup %s failed: %s", uid, e)
        except Exception as e:  # noqa: BLE001
            log.debug("user lookup %s failed: %s", uid, e)
        return None


def list_running(org: str | None, timeout: int, api: BrevAPI | None = None, org_id: str | None = None) -> list[Instance]:
    cmd = ["brev", "ls", "--all", "--json", "--no-check-latest"]
    cmd += org_flags(org)
    p = run(cmd, timeout)
    if p.returncode != 0:
        raise RuntimeError(f"brev ls failed: {p.stderr.strip() or p.stdout.strip()}")
    data = json.loads(p.stdout)
    items = data.get("workspaces") or []  # null when empty
    extra: dict[str, dict] = {}
    if api and org_id and items:
        try:
            extra = {w["id"]: w for w in api.workspaces(org_id)}
        except Exception as e:  # noqa: BLE001
            log.warning("REST enrichment failed (creator/uptime/cost unavailable): %s", e)
    out = []
    for w in items:
        status = str(w.get("status") or w.get("Status") or "").upper()
        name = w.get("name") or w.get("Name")
        if extra.get(w.get("id")):
            w = {**w, **extra[w["id"]]}
            if api and w.get("createdByUserId"):
                label = api.user_label(w["createdByUserId"])
                if label:
                    w["created_by"] = label
                else:  # unresolved: no creator this poll rather than a raw uid as account name
                    log.warning("%s: creator %s unresolved; not budgeted this poll", name, w["createdByUserId"])
            w["status"] = status  # keep CLI casing
            w["instance_type"] = w.get("instance_type") or w.get("instanceType")
        if name and status == "RUNNING":
            out.append(Instance(name=name, org=org, status=status, raw=w))
    return out


# Remote probe: plain POSIX sh, key=value lines. CPU = delta of two /proc/stat
# samples 1s apart. GPU lines only when nvidia-smi exists.
# Remote probe: POSIX sh, key=value lines. Samples once per second for __N__ seconds and
# reports PEAK cpu / gpu util / gpu mem over the window, so short spikes are not missed.
_PROBE_TMPL = r"""
N=__N__
read_cpu() { awk '/^cpu /{print $2+$3+$4+$5+$6+$7+$8, $5+$6}' /proc/stat; }
HAVE_GPU=0
if command -v nvidia-smi >/dev/null 2>&1; then HAVE_GPU=1; fi
set -- $(read_cpu); t1=$1; i1=$2
maxc=0; G=""; k=0
while [ $k -lt $N ]; do
  sleep 1
  set -- $(read_cpu); t2=$1; i2=$2
  c=$(awk -v t1=$t1 -v t2=$t2 -v i1=$i1 -v i2=$i2 'BEGIN{d=t2-t1; v=(d>0) ? 100*(1-(i2-i1)/d) : 0; printf "%.1f", v}')
  maxc=$(awk -v a=$maxc -v b=$c 'BEGIN{printf "%.1f", (b>a) ? b : a}')
  t1=$t2; i1=$i2
  if [ $HAVE_GPU = 1 ]; then
    G="$G
$(nvidia-smi --query-gpu=utilization.gpu,memory.used,memory.total --format=csv,noheader,nounits 2>/dev/null)"
  fi
  k=$((k+1))
done
echo "cpu_percent=$maxc"
awk '/^MemTotal/{t=$2}/^MemAvailable/{a=$2}END{v=(t>0) ? 100*(t-a)/t : 0; printf "ram_percent=%.1f\n", v}' /proc/meminfo
df -P / | awk 'NR==2{gsub("%","",$5); print "disk_percent=" $5}'
if [ $HAVE_GPU = 1 ]; then
  n=$(nvidia-smi -L 2>/dev/null | grep -c '^GPU ')
  printf '%s\n' "$G" |
  awk -F', *' -v n="$n" '$1 ~ /^[0-9.]+$/ && $2 ~ /^[0-9.]+$/ && $3 ~ /^[0-9.]+$/ {u=$1+0; if(u>mu)mu=u; mem=($3>0)?100*$2/$3:0; if(mem>mm)mm=mem; r++}
    END{if(r>0 && n>0) printf "gpu_count=%d\ngpu_util_percent=%.1f\ngpu_mem_percent=%.1f\n", n, mu, mm}'
fi
"""


def build_probe(seconds: int = 1) -> str:
    return _PROBE_TMPL.replace("__N__", str(max(1, int(seconds))))


PROBE = build_probe(1)


def _brev_exec(inst: Instance, timeout: int) -> subprocess.CompletedProcess:
    cmd = ["brev", "exec", "--no-check-latest"] + org_flags(inst.org)
    return run(cmd + [inst.name, PROBE], timeout)


def _direct_ssh(inst: Instance, key: str, timeout: int) -> subprocess.CompletedProcess:
    host, port, user = inst.ssh_target  # type: ignore[misc]
    cmd = [
        "ssh", "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes", "-o", "StrictHostKeyChecking=accept-new",
        "-o", f"ConnectTimeout={min(timeout, 20)}", "-i", str(Path(key).expanduser()),
        "-p", str(port), f"{user}@{host}", "sh -s",
    ]
    return subprocess.run(cmd, input=PROBE, capture_output=True, text=True, timeout=timeout)


def collect(inst: Instance, timeout: int, key: str | None = None) -> dict[str, float]:
    """Direct SSH (key from config) when target known, else/then `brev exec`."""
    attempts: list[Callable[[], subprocess.CompletedProcess]] = []
    if key and inst.ssh_target:
        attempts.append(lambda: _direct_ssh(inst, key, timeout))
    attempts.append(lambda: _brev_exec(inst, timeout))
    errs: list[str] = []
    p = None
    for attempt in attempts:
        try:
            p = attempt()
        except subprocess.TimeoutExpired:
            errs.append(f"timed out after {timeout}s")
            continue
        if p.returncode == 0 and "cpu_percent=" in p.stdout:
            break
        errs.append((p.stderr.strip() or p.stdout.strip() or f"exit {p.returncode}").splitlines()[-1][:160])
        p = None
    if p is None:
        msg = "; ".join(dict.fromkeys(errs))  # drop duplicate messages from the two attempts
        if "Permission denied (publickey)" in msg:
            msg += " [no SSH access for this login/key on this instance; instances made by other users may not trust it]"
        raise RuntimeError(msg)
    m: dict[str, float] = {}
    for line in p.stdout.splitlines():
        k, sep, v = line.strip().partition("=")
        if sep and k in {
            "cpu_percent", "ram_percent", "disk_percent",
            "gpu_count", "gpu_util_percent", "gpu_mem_percent",
        }:
            try:
                m[k] = float(v)
            except ValueError:
                pass
    if "cpu_percent" not in m:
        raise RuntimeError(f"unparseable probe output: {p.stdout[:200]!r}")
    return m


# --------------------------------------------------------------------------
# Idle logic
# --------------------------------------------------------------------------

# idle-config key -> metric key
RULES = {
    "cpu_percent_below": "cpu_percent",
    "ram_percent_below": "ram_percent",
    "gpu_util_percent_below": "gpu_util_percent",
    "gpu_mem_percent_below": "gpu_mem_percent",
}


def is_idle(metrics: dict[str, float], idle_cfg: dict, expects_gpu: bool = False) -> bool:
    """Idle = every configured threshold satisfied. GPU rules skipped on CPU-only."""
    if expects_gpu and "gpu_util_percent" not in metrics:
        return False  # GPU instance but GPU stats failed: cannot confirm idle
    checked = 0
    for rule, key in RULES.items():
        thr = idle_cfg.get(rule)
        if thr is None or key not in metrics:
            continue
        checked += 1
        if metrics[key] >= thr:
            return False
    return checked > 0


@dataclass
class State:
    idle_since: float | None = None
    last_alert: float | None = None
    warned_at: float | None = None  # when the "will be deleted" warning went out


# --------------------------------------------------------------------------
# Alert adapters  (extend: subclass AlertAdapter + @register("type"))
# --------------------------------------------------------------------------


@dataclass
class Alert:
    instance: str
    org: str | None
    idle_minutes: float
    metrics: dict[str, float]
    message: str | None = None  # set for non-idle alerts (enforcement)
    kind: str = "idle"
    kill_in_minutes: float | None = None  # idle warning: deletion countdown
    details: dict[str, str] = field(default_factory=dict)  # enforce: creator / reason / result

    def markdown(self) -> str:
        """Discord-style markdown version of text(); report messages are already markdown."""
        org = f" \N{MIDDLE DOT} org `{self.org}`" if self.org else ""
        if self.kind == "enforce" and self.details:
            d = self.details
            result = d.get("result", "")
            icon, title = (("\N{WASTEBASKET}", "Instance deleted") if result == "deleted"
                           else ("\N{CROSS MARK}", "Delete FAILED") if result.startswith("FAILED")
                           else ("\N{LEFT-POINTING MAGNIFYING GLASS}", "Would delete (dry run)"))
            return (f"### {icon} {title}\n**`{self.instance}`**{org}\n"
                    f"> **Creator:** {d.get('creator') or 'unknown'}\n"
                    f"> **Reason:** {d.get('reason', '')}\n"
                    f"> **Result:** {result}")
        if self.message or self.kind != "idle":
            return self.text()
        metrics = ", ".join(f"{k}={v}" for k, v in sorted(self.metrics.items()))
        todo = (f"\N{HOURGLASS WITH FLOWING SAND} Will be **deleted in {self.kill_in_minutes:g} min** unless it becomes active again."
                if self.kill_in_minutes is not None else "Check and close it.")
        out = (f"### \N{WARNING SIGN} Idle Brev instance\n**`{self.instance}`**{org}\n"
               f"> Idle for **{self.idle_minutes:.0f} min**, still running.\n> {todo}")
        return out + (f"\n-# {metrics}" if metrics else "")

    def text(self) -> str:
        if self.message:
            return self.message
        m = ", ".join(f"{k}={v}" for k, v in sorted(self.metrics.items()))
        org = f" (org {self.org})" if self.org else ""
        todo = (f"It will be DELETED in {self.kill_in_minutes:g} min unless it becomes active again."
                if self.kill_in_minutes is not None else "Check and close it.")
        return f"Brev instance '{self.instance}'{org} idle for {self.idle_minutes:.0f} min, still running. {todo} [{m}]"


class AlertAdapter:
    kind = "?"

    def __init__(self, name: str, cfg: dict):
        self.name, self.cfg = name, cfg
        self.last_sent: float | None = None
        self.last_error: str | None = None
        self.sent_count = 0

    def target(self) -> str:
        """Short, secret-free description for the console."""
        return ""

    def send(self, alert: Alert) -> None:
        raise NotImplementedError


ADAPTERS: dict[str, type[AlertAdapter]] = {}


def register(kind: str) -> Callable[[type[AlertAdapter]], type[AlertAdapter]]:
    def deco(cls: type[AlertAdapter]) -> type[AlertAdapter]:
        cls.kind = kind
        ADAPTERS[kind] = cls
        return cls
    return deco


@register("log")
class LogAdapter(AlertAdapter):
    def send(self, alert: Alert) -> None:
        log.error("ALARM %s", alert.text())

    def target(self) -> str:
        return "log"


@register("webhook")
class WebhookAdapter(AlertAdapter):
    """POST JSON. `payload_key` (default "text") fits Slack/Mattermost/Teams-style hooks.
    `markdown = true` sends the formatted Discord-style version of the alert."""

    def send(self, alert: Alert) -> None:
        body = {
            self.cfg.get("payload_key", "text"): alert.markdown() if self.cfg.get("markdown") else alert.text(),
        }
        req = urllib.request.Request(
            self.cfg["url"],
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json", "User-Agent": "brev-watchdog",  # Discord/Cloudflare 403 the default urllib UA
                     **self.cfg.get("headers", {})},
        )
        urllib.request.urlopen(req, timeout=15).read()

    def target(self) -> str:
        from urllib.parse import urlparse

        return urlparse(self.cfg.get("url", "")).netloc  # host only, never the secret path


@register("command")
class CommandAdapter(AlertAdapter):
    """Run a command; alert JSON on stdin, text in $WATCHDOG_MESSAGE."""

    def send(self, alert: Alert) -> None:
        import os

        env = {**os.environ, "WATCHDOG_MESSAGE": alert.text(), "WATCHDOG_INSTANCE": alert.instance}
        subprocess.run(
            self.cfg["command"], shell=True, env=env, timeout=60, check=True,
            input=json.dumps({"kind": alert.kind, "instance": alert.instance, "org": alert.org,
                              "idle_minutes": alert.idle_minutes, "kill_in_minutes": alert.kill_in_minutes,
                              "metrics": alert.metrics}),
            text=True,
        )

    def target(self) -> str:
        return str(self.cfg.get("command", "")).split(" ")[0]


def build_adapters(cfg: dict) -> list[AlertAdapter]:
    out = []
    for name, acfg in cfg["alerts"].items():
        if not acfg.get("enabled", True):
            continue
        kind = acfg.get("type")
        if kind not in ADAPTERS:
            raise SystemExit(f"alert '{name}': unknown type {kind!r}; known: {sorted(ADAPTERS)}")
        out.append(ADAPTERS[kind](name, acfg))
    return out



def notify(adapters: list[AlertAdapter], alert: Alert, now: float) -> int:
    """Send to every adapter; returns how many succeeded."""
    ok = 0
    for a in adapters:
        try:
            a.send(alert)
            a.last_sent, a.last_error = now, None
            a.sent_count += 1
            ok += 1
        except Exception as e:  # noqa: BLE001
            a.last_error = str(e)
            log.error("adapter %s failed: %s", a.name, e)
    return ok


PENDING_MAX = 50
PENDING_MAX_AGE = 24 * 3600  # undelivered kill notices older than this are dropped


def notify_durable(adapters: list[AlertAdapter], alert: Alert, now: float, ledger: "Ledger") -> int:
    """Like notify(), but a failed delivery is queued in the ledger and retried every poll
    (survives restarts), so a webhook outage cannot swallow a kill notice."""
    text, ok = alert.text(), 0
    pending = ledger.meta.setdefault("pending", [])
    for a in adapters:
        try:
            a.send(alert)
            a.last_sent, a.last_error = now, None
            a.sent_count += 1
            ok += 1
        except Exception as e:  # noqa: BLE001
            a.last_error = str(e)
            log.error("adapter %s failed: %s; will retry", a.name, e)
            pending.append({"adapter": a.name, "message": text, "kind": alert.kind,
                            "instance": alert.instance, "org": alert.org, "details": alert.details, "ts": now})
    del pending[:-PENDING_MAX]
    if len(pending) or not ok:
        ledger.save()
    return ok


def flush_pending(adapters: list[AlertAdapter], ledger: "Ledger") -> None:
    """Retry queued notices (per adapter). Drops notices for removed adapters or older than 24h."""
    pending = ledger.meta.get("pending")
    if not pending:
        return
    by_name = {a.name: a for a in adapters}
    now, left = time.time(), []
    for n in pending:
        a = by_name.get(n["adapter"])
        if a is None or now - n["ts"] > PENDING_MAX_AGE:
            log.warning("dropping undelivered notice for %s: %s", n["adapter"], n["message"][:80])
            continue
        try:
            a.send(Alert(n.get("instance", "-"), n.get("org"), 0.0, {}, message=n["message"], kind=n["kind"],
                         details=n.get("details", {})))
            a.last_sent, a.last_error = now, None
            a.sent_count += 1
            log.info("delivered queued notice to %s", a.name)
        except Exception as e:  # noqa: BLE001
            a.last_error = str(e)
            left.append(n)
    ledger.meta["pending"] = left
    ledger.save()


# --------------------------------------------------------------------------
# Enforcement: credit budget per account, designated launchable. Deletes instances.
# --------------------------------------------------------------------------


class Ledger:
    """Persistent per-account spend. Per instance we keep the highest cost estimate seen, so
    the account total keeps counting instances that were deleted since."""

    def __init__(self, path: Path, persist: bool):
        self.path, self.persist = path, persist
        self.data: dict[str, dict[str, float]] = {}
        self.billed_keys: set[str] = set()  # instances with billed data this poll (estimate not used)
        self.meta: dict = {}  # e.g. report_last (date of last daily report)
        if path.exists():
            try:
                obj = json.loads(path.read_text())
                self.data, self.meta = obj["accounts"], obj.get("meta", {})
            except Exception as e:  # noqa: BLE001
                bak = path.with_suffix(".corrupt")
                log.error("ledger %s unreadable (%s); moved to %s, starting empty", path, e, bak)
                if persist:
                    path.replace(bak)

    def record(self, account: str, inst_key: str, cost: float) -> None:
        d = self.data.setdefault(account, {})
        d[inst_key] = max(d.get(inst_key, 0.0), cost)

    def set_billed(self, account: str, inst_key: str, cost: float) -> None:
        """Billed cost is authoritative: overwrites any earlier estimate for this instance."""
        self.data.setdefault(account, {})[inst_key] = cost
        self.billed_keys.add(inst_key)

    def total(self, account: str) -> float:
        return sum(self.data.get(account, {}).values())

    def save(self) -> None:
        if not self.persist:
            return
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"accounts": self.data, "meta": self.meta}, indent=1))
        tmp.replace(self.path)


def launchable_violation(inst: Instance, lcfg: dict) -> str | None:
    """Reason string if inst was not made from an allowed launchable; None if ok or unknown.
    Unknown (no launchable key in the instance data at all) is never a violation: fail safe."""
    allowed = {str(x) for x in lcfg["ids"]}
    if not allowed:
        return None
    if inst.created_at and (datetime.now(timezone.utc) - inst.created_at).total_seconds() < lcfg["grace_minutes"] * 60:
        return None
    for k in lcfg["fields"]:
        if k in inst.raw:
            v = inst.raw[k]
            if isinstance(v, dict):
                v = v.get("id") or v.get("name")
            if v and str(v) in allowed:
                return None
            return f"not created from designated launchable (found {v or 'none'!r} in '{k}')"
    log.debug("%s: no launchable field in %s; cannot judge", inst.name, sorted(inst.raw))
    return None


RETRY_KILL_MINUTES = 15  # `brev delete` is async; do not re-issue sooner than this


@dataclass
class KillRecord:
    when: float
    name: str
    org: str | None
    account: str | None
    reason: str
    result: str  # deleted | would delete | FAILED: ...


def kill_instance(inst: Instance, timeout: int) -> None:
    cmd = ["brev", "delete", "--no-check-latest"] + org_flags(inst.org)
    p = run(cmd + [inst.key], timeout)
    if p.returncode != 0:
        raise RuntimeError((p.stderr.strip() or p.stdout.strip() or f"exit {p.returncode}").splitlines()[-1][:160])


def enforce(cfg: dict, instances: list[Instance], adapters: list[AlertAdapter], dry: bool,
            ui: "UI", ledger: Ledger, timeout: int) -> list[Instance]:
    """Update ledger, delete offenders. Returns instances still to be probed."""
    ccfg, lcfg = cfg["credits"], cfg["launchable"]
    live = bool(cfg.get("enforce")) and not dry
    now = time.time()
    for i in instances:
        if not i.creator and (i.org, i.key) not in ui.warned_no_creator:
            ui.warned_no_creator.add((i.org, i.key))
            log.warning("%s: creator unknown; credit budget cannot apply to it", i.name)
        if i.creator and i.credits_used is not None and i.ledger_key not in ledger.billed_keys:
            ledger.record(i.creator, i.ledger_key, i.credits_used)  # estimate only until billing reports it
    ledger.save()
    ui.usage = {a: ledger.total(a) for a in ledger.data}
    ui.top_inst = {a: max(d.values(), default=0.0) for a, d in ledger.data.items()}
    ui.spend = {}
    keep: list[Instance] = []
    for i in instances:
        acct = i.creator
        reason = None
        if acct and acct not in ccfg["exempt"]:
            limit = ccfg["accounts"].get(acct, ccfg["default_max_usd"])
            if limit is not None:
                spent = ledger.total(acct)
                ui.spend[acct] = (spent, float(limit))
                if spent >= limit:
                    reason = f"account {acct} spent ${spent:.2f}, limit ${float(limit):.2f}"
            per_inst = ccfg.get("per_instance_max_usd")
            if per_inst is not None and not reason:
                inst_spent = ledger.data.get(acct, {}).get(i.ledger_key, 0.0)
                if inst_spent >= float(per_inst):
                    reason = f"instance {i.name} spent ${inst_spent:.2f}, per-instance limit ${float(per_inst):.2f}"
            reason = reason or launchable_violation(i, lcfg)
        elif not acct:
            reason = launchable_violation(i, lcfg)
        if not reason:
            keep.append(i)
            continue
        kid = (i.org, i.key)
        last = ui.kill_times.get(kid)
        if last is not None and now - last < RETRY_KILL_MINUTES * 60:
            if live:
                continue  # delete in flight: neither retry nor probe
            keep.append(i)
            continue
        if apply_kill(i, reason, live, adapters, ui, timeout, now, ledger) != "deleted":
            keep.append(i)  # dry-run or failed: still probe it
    return keep


def apply_kill(i: Instance, reason: str, live: bool, adapters: list[AlertAdapter], ui: "UI",
               timeout: int, now: float, ledger: Ledger) -> str:
    """Delete `i` (only when live), record it, tell the channels. Returns the result string."""
    kid = (i.org, i.key)
    ui.kill_times[kid] = now
    if not live:
        result = "would delete (enforce off or --dry-run)"
        log.warning("ENFORCE %s: %s -> %s", i.name, reason, result)
    else:
        try:
            kill_instance(i, timeout)
            result = "deleted"
            log.error("ENFORCE deleted %s: %s", i.name, reason)
        except Exception as e:  # noqa: BLE001
            result = f"FAILED: {e}"
            log.error("ENFORCE delete of %s failed: %s", i.name, e)
            ui.kill_times.pop(kid, None)  # retry next poll
    ui.kills.append(KillRecord(now, i.name, i.org, i.creator, reason, result))
    del ui.kills[:-20]
    if live:
        msg = f"Brev instance '{i.name}' (org {i.org}, creator {i.creator}): {reason}. Delete result: {result}."
        details = {"creator": i.creator or "", "reason": reason, "result": result}
        notify_durable(adapters, Alert(i.name, i.org, 0.0, {}, message=msg, kind="enforce", details=details), now, ledger)
    return result


# --------------------------------------------------------------------------
# Usage history (SQLite)
# --------------------------------------------------------------------------


def account_limit(cfg: dict, acct: str) -> float | None:
    c = cfg["credits"]
    if acct in c["exempt"]:
        return None
    lim = c["accounts"].get(acct, c["default_max_usd"])
    return None if lim is None else float(lim)


class History:
    """Append-only usage log. ts = unix seconds (UTC). Failures are logged, never raised."""

    SCHEMA = """
    CREATE TABLE IF NOT EXISTS samples (
      ts INTEGER NOT NULL, org TEXT, instance_id TEXT, instance TEXT NOT NULL, creator TEXT, machine TEXT,
      status TEXT NOT NULL,            -- active | idle | alarm | no_metrics
      cpu_percent REAL, ram_percent REAL, disk_percent REAL, gpu_util_percent REAL, gpu_mem_percent REAL,
      est_cost_usd REAL, error TEXT);
    CREATE INDEX IF NOT EXISTS samples_ts ON samples(ts);
    CREATE INDEX IF NOT EXISTS samples_inst ON samples(instance, ts);
    CREATE TABLE IF NOT EXISTS account_spend (
      ts INTEGER NOT NULL, account TEXT NOT NULL, spent_usd REAL NOT NULL, limit_usd REAL);
    CREATE INDEX IF NOT EXISTS account_spend_acct ON account_spend(account, ts);
    """

    def __init__(self, path: Path, retention_days: int):
        self.path, self.retention = path, retention_days
        try:
            with self._conn() as c:
                c.executescript(self.SCHEMA)
        except sqlite3.Error as e:
            log.error("history db %s unusable: %s", path, e)

    def _conn(self) -> sqlite3.Connection:
        c = sqlite3.connect(self.path, timeout=10)
        c.execute("PRAGMA journal_mode=WAL")
        return c

    def record(self, ts: float, rows: list["Row"], cfg: dict, ledger: "Ledger") -> None:
        t = int(ts)
        samples = []
        for r in rows:
            i, m = r.inst, r.metrics or {}
            status = "no_metrics" if r.error else "alarm" if r.alarmed else "idle" if r.idle else "active"
            samples.append((t, i.org, i.key, i.name, i.creator, i.machine, status,
                            m.get("cpu_percent"), m.get("ram_percent"), m.get("disk_percent"),
                            m.get("gpu_util_percent"), m.get("gpu_mem_percent"), i.credits_used, r.error))
        spend = [(t, a, ledger.total(a), account_limit(cfg, a)) for a in sorted(set(ledger.data) | set(cfg["credits"]["accounts"]))]
        try:
            with self._conn() as c:  # one transaction
                c.executemany("INSERT INTO samples VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", samples)
                c.executemany("INSERT INTO account_spend VALUES (?,?,?,?)", spend)
                if self.retention > 0:
                    cut = t - self.retention * 86400
                    c.execute("DELETE FROM samples WHERE ts < ?", (cut,))
                    c.execute("DELETE FROM account_spend WHERE ts < ?", (cut,))
        except sqlite3.Error as e:
            log.error("history write failed: %s", e)


# --------------------------------------------------------------------------
# Daily credits report
# --------------------------------------------------------------------------

REPORT_MAX_CHARS = 1900  # Discord rejects > 2000
REPORT_RETRY_MINUTES = 30  # wait this long after a failed daily-report delivery


def progress_bar(pct: float, width: int = 10) -> str:
    n = min(max(round(width * pct / 100), 0), width)
    return "\N{FULL BLOCK}" * n + "\N{LIGHT SHADE}" * (width - n)


def _fmt(tpl: str, **kw) -> str:
    try:
        return tpl.format(**kw)
    except (KeyError, IndexError, ValueError) as e:
        raise ValueError(f"bad report template {tpl!r}: {type(e).__name__} {e}") from e


def validate_idle(cfg: dict) -> None:
    k = cfg["idle"].get("kill_after_minutes")
    if k is not None and not (isinstance(k, (int, float)) and k > 0):
        raise SystemExit(f"idle.kill_after_minutes must be a positive number, got {k!r}")


def validate_report(cfg: dict) -> None:
    r = cfg["report"]
    try:
        h, m = r["time"].split(":")
        assert 0 <= int(h) < 24 and 0 <= int(m) < 60
    except Exception:  # noqa: BLE001
        raise SystemExit(f"report.time must be HH:MM, got {r['time']!r}")
    try:
        _fmt(r["template"], date="", lines="")
        _fmt(r["line_template"], account="", spent=0.0, limit=0.0, left=0.0, percent_used=0.0, flag="", bar="")
        _fmt(r["unlimited_line_template"], account="", spent=0.0)
    except ValueError as e:
        raise SystemExit(str(e))
    unknown = set(r["channels"]) - set(cfg["alerts"])
    if unknown:
        raise SystemExit(f"report.channels: unknown alert channel(s) {sorted(unknown)}")


def build_report(cfg: dict, ledger: Ledger) -> str:
    r, c = cfg["report"], cfg["credits"]
    rows: list[tuple[float, str]] = []  # (credits left, line); least left first
    for acct in set(ledger.data) | set(c["accounts"]):
        if r["hide_exempt"] and acct in c["exempt"]:
            continue
        spent = ledger.total(acct)
        limit = account_limit(cfg, acct)
        if limit is None:
            per_inst = c.get("per_instance_max_usd")
            if per_inst is not None and acct not in c["exempt"]:
                # no account total cap: show the highest instance against the per-instance cap
                cap = float(per_inst)
                top = max(ledger.data.get(acct, {}).values(), default=0.0)
                pct = 100 * top / cap if cap > 0 else 100.0
                flag = "\N{POLICE CARS REVOLVING LIGHT} OVER BUDGET " if pct >= 100 else \
                       "\N{WARNING SIGN} LOW " if pct >= r["low_percent"] else ""
                line = (f"{flag}**{acct}**\n> {progress_bar(pct)} **{pct:.0f}%** \N{MIDDLE DOT} top instance "
                        f"${top:,.2f} of ${cap:,.2f} cap \N{MIDDLE DOT} total spent ${spent:,.2f}")
                rows.append((max(cap - top, 0.0), line))
                continue
            line = _fmt(r["unlimited_line_template"], account=acct, spent=spent)
            rows.append((float("inf"), line))
            continue
        left = max(limit - spent, 0.0)
        pct = 100 * spent / limit if limit > 0 else 100.0
        flag = "\N{POLICE CARS REVOLVING LIGHT} OVER BUDGET " if pct >= 100 else \
               "\N{WARNING SIGN} LOW " if pct >= r["low_percent"] else ""
        rows.append((left, _fmt(r["line_template"], account=acct, spent=spent, limit=limit,
                                left=left, percent_used=pct, flag=flag, bar=progress_bar(pct))))
    lines = "\n".join(line for _, line in sorted(rows)) or "no accounts tracked yet"
    text = _fmt(r["template"], date=datetime.now().strftime("%Y-%m-%d"), lines=lines).strip()
    if len(text) <= REPORT_MAX_CHARS:
        return text
    cut = text[:REPORT_MAX_CHARS - 1]
    if "\n" in cut:  # drop the partial last line
        cut = cut[:cut.rindex("\n")]
    return cut + "\N{HORIZONTAL ELLIPSIS}"


def maybe_report(cfg: dict, adapters: list[AlertAdapter], ledger: Ledger, ui: "UI", dry: bool,
                 force: bool = False) -> None:
    r = cfg["report"]
    if not (r["enabled"] or force):
        return
    now = datetime.now()
    today = now.date().isoformat()
    if not force:
        h, m = map(int, r["time"].split(":"))
        if ledger.meta.get("report_last") == today or (now.hour, now.minute) < (h, m):
            return
        if time.time() - ui.report_attempt < REPORT_RETRY_MINUTES * 60:
            return  # last delivery failed; back off
    text = build_report(cfg, ledger)
    if dry:
        Console().print(Panel(Text(text), title="daily report (dry-run, not sent)", title_align="left"))
        return
    chosen = [a for a in adapters if not r["channels"] or a.name in r["channels"]]
    sent = notify(chosen, Alert("-", None, 0.0, {}, message=text, kind="report"), time.time())
    if sent and not force:
        ledger.meta["report_last"] = today
        ledger.save()
    if sent:
        ui.report_attempt = 0.0
        log.info("daily report sent to %d channel(s)", sent)
    else:
        if not force:
            ui.report_attempt = time.time()
        log.error("daily report: no channel delivered%s", "" if force else f"; retry in {REPORT_RETRY_MINUTES} min")


# --------------------------------------------------------------------------
# Polling
# --------------------------------------------------------------------------


@dataclass
class Row:
    inst: Instance
    metrics: dict[str, float] | None
    error: str | None
    idle: bool = False
    idle_minutes: float = 0.0
    alarmed: bool = False  # alarm raised and instance still idle
    kill_in: float | None = None  # minutes until idle-deletion (warning sent)
    last_alert: float | None = None


@dataclass
class UI:
    """Shared state the Live view renders from."""

    rows: list[Row] = field(default_factory=list)
    polling: bool = True
    last_poll: float | None = None
    next_poll: float | None = None
    list_errors: list[str] = field(default_factory=list)
    balances: dict[str, float | None] = field(default_factory=dict)
    spend: dict[str, tuple[float, float]] = field(default_factory=dict)  # account -> (spent, limit)
    usage: dict[str, float] = field(default_factory=dict)  # account -> total spent (all ledger accounts)
    top_inst: dict[str, float] = field(default_factory=dict)  # account -> highest single-instance spend
    kills: list[KillRecord] = field(default_factory=list)
    kill_times: dict[tuple, float] = field(default_factory=dict)
    report_now: bool = False
    billing_ok: bool = True  # billed usage fetched this poll (False = running on estimates)
    warned_no_creator: set = field(default_factory=set)
    report_attempt: float = 0.0  # last failed daily-report attempt (monotonic-ish, time.time())


def poll(cfg: dict, states: dict[tuple, State], adapters: list[AlertAdapter], dry: bool, ui: UI, ledger: Ledger, history: History | None = None) -> None:
    to = cfg["exec_timeout_seconds"]
    instances: list[Instance] = []
    errors: list[str] = []
    api = (BrevAPI(cfg["api_base"], known_users=ledger.meta.setdefault("users", {}),
                   api_key=os.environ.get("BREV_API_KEY") if API_KEY_MODE else None)
           if cfg.get("api_base") else None)
    ui.balances = {}
    flush_pending(adapters, ledger)
    billed_orgs: list[str] = []
    ledger.billed_keys = set()
    ui.billing_ok = not cfg["credits"]["use_billing"]
    targets: list[tuple[str | None, str | None]] = [(o, None) for o in cfg["orgs"] or [None]]
    if API_KEY_MODE:  # the key fixes the org(s); `brev ls orgs` and --org are not available
        try:
            if not api:
                raise RuntimeError("api_base is required with an API key")
            found = [(o.get("name"), o.get("id")) for o in api.get("/api/organizations") or []]
            targets = [t for t in found if not cfg["orgs"] or t[0] in cfg["orgs"] or t[1] in cfg["orgs"]]
            if not targets:
                raise RuntimeError(f"API key sees no matching organization (orgs={cfg['orgs'] or 'any'})")
        except Exception as e:  # noqa: BLE001
            errors.append(f"org discovery failed: {e}")
            log.error(errors[-1])
            targets = []
    for org, org_id in targets:
        try:
            if org and not org_id:
                org, org_id = resolve_org(org, to)
            if org and org_id and api:
                ui.balances[org] = api.balance(org_id)
            if api and org_id and cfg["credits"]["use_billing"]:
                billed_orgs.append(org_id)
            instances += list_running(org, to, api, org_id)
        except Exception as e:  # noqa: BLE001
            errors.append(f"list failed (org={org}): {e}")
            log.error(errors[-1])
    for org_id in billed_orgs:  # billed spend per user: authoritative for finished/deleted instances
        try:
            for (acct, env), cost in api.billed_by_env(org_id, cfg["credits"]["billing_since"]).items():
                ledger.set_billed(acct, env, cost)
            ui.billing_ok = True
        except Exception as e:  # noqa: BLE001
            ui.billing_ok = False
            log.warning("billed usage unavailable, falling back to estimates: %s", e)
    instances = [i for i in instances if i.name not in cfg["ignore"]]
    log.info("%d running instance(s)", len(instances))
    if not errors:  # a failed listing must never look like "all clear" to enforcement
        instances = enforce(cfg, instances, adapters, dry, ui, ledger, to)

    def probe(i: Instance):
        try:
            return i, collect(i, to, cfg.get("ssh_key")), None
        except Exception as e:  # noqa: BLE001
            return i, None, e

    with ThreadPoolExecutor(max_workers=cfg["max_parallel"]) as ex:
        results = list(ex.map(probe, instances))

    now = time.time()
    seen = set()
    idle_cfg = cfg["idle"]
    rows: list[Row] = []
    for inst, metrics, err in results:
        key = (inst.org, inst.name)
        seen.add(key)
        st = states.setdefault(key, State())
        if err or metrics is None:
            log.warning("%s: metrics unavailable: %s", inst.name, str(err).splitlines()[0] if err else "")
            rows.append(Row(inst, None, str(err).strip().splitlines()[0] if err else "unknown",
                            last_alert=st.last_alert, alarmed=st.last_alert is not None))
            continue  # unknown != idle; keep state untouched
        if inst.expects_gpu and "gpu_util_percent" not in metrics:
            log.warning("%s: GPU instance but no GPU stats (driver down?); not judged idle", inst.name)
        idle = is_idle(metrics, idle_cfg, inst.expects_gpu)
        log.info("%s: %s idle=%s", inst.name, metrics, idle)
        row = Row(inst, metrics, None, idle=idle)
        rows.append(row)
        if dry:
            continue
        if not idle:
            st.idle_since = st.last_alert = st.warned_at = None
            continue
        st.idle_since = st.idle_since or now
        row.idle_minutes = (now - st.idle_since) / 60
        kill_min = idle_cfg.get("kill_after_minutes")
        kill_on = (kill_min is not None and bool(cfg.get("enforce"))
                   and inst.creator not in cfg["credits"]["exempt"])
        if kill_on and st.warned_at is not None:
            lastk = ui.kill_times.get((inst.org, inst.key))
            if lastk is not None and now - lastk < RETRY_KILL_MINUTES * 60:
                row.alarmed, row.last_alert = True, st.last_alert
                continue  # delete in flight
            if (now - st.warned_at) / 60 >= kill_min:
                apply_kill(inst, f"idle {row.idle_minutes:.0f} min, warned {(now - st.warned_at) / 60:.0f} min ago",
                           True, adapters, ui, to, now, ledger)
                row.alarmed, row.last_alert = True, st.last_alert
                continue
        due = st.last_alert is None or (now - st.last_alert) / 60 >= idle_cfg["realert_minutes"]
        if row.idle_minutes >= idle_cfg["idle_minutes"] and due:
            if kill_on and st.warned_at is None:
                st.warned_at = now
            alert = Alert(inst.name, inst.org, row.idle_minutes, metrics,
                          kill_in_minutes=kill_min if (kill_on and st.warned_at == now) else None)
            notify(adapters, alert, now)
            st.last_alert = now
        if kill_on and st.warned_at is not None:
            row.kill_in = max(kill_min - (now - st.warned_at) / 60, 0.0)
        row.last_alert = st.last_alert
        row.alarmed = st.last_alert is not None
    for key in set(states) - seen:  # instance stopped/deleted
        del states[key]
    ui.rows, ui.list_errors, ui.last_poll = rows, errors, now
    if history and not dry:
        history.record(now, rows, cfg, ledger)
    if not errors:
        maybe_report(cfg, adapters, ledger, ui, dry, force=ui.report_now)
        ui.report_now = False


# --------------------------------------------------------------------------
# Rich rendering
# --------------------------------------------------------------------------

NA = Text("n/a", style="dim")


def fmt_pct(v: float | None, idle_below: float | None = None, warn_above: float | None = None) -> Text:
    if v is None:
        return NA
    style = "green"
    if idle_below is not None and v < idle_below:
        style = "yellow"  # below idle threshold: contributes to idleness
    if warn_above is not None and v >= warn_above:
        style = "red"
    return Text(f"{v:.0f}%", style=style)


def fmt_dur(seconds: float) -> str:
    seconds = int(seconds)
    d, r = divmod(seconds, 86400)
    h, r = divmod(r, 3600)
    m = r // 60
    return f"{d}d {h}h" if d else f"{h}h {m}m" if h else f"{m}m"


def status_cell(row: Row, idle_cfg: dict) -> Text:
    if row.error:
        return Text("NO METRICS", style="bold magenta")
    if row.alarmed:
        return Text("ALARM", style="bold white on red")
    if row.idle:
        return Text(f"idle {row.idle_minutes:.0f}/{idle_cfg['idle_minutes']}m", style="yellow")
    return Text("active", style="green")


def instances_table(ui: UI, idle_cfg: dict) -> Table:
    t = Table(title="Running instances", title_justify="left", expand=True, header_style="bold cyan")
    for col, kw in [
        ("Instance", {}), ("Org", {}), ("Machine", {}), ("Creator", {}), ("Age", {"justify": "right"}),
        ("$/h", {"justify": "right"}), ("Est. $", {"justify": "right"}), ("CPU", {"justify": "right"}), ("RAM", {"justify": "right"}),
        ("Disk", {"justify": "right"}), ("GPU", {"justify": "right"}), ("GPU mem", {"justify": "right"}),
        ("Status", {}),
    ]:
        t.add_column(col, **kw)
    if not ui.rows:
        t.add_row(Text("no running instances", style="dim"))
    now = datetime.now(timezone.utc)
    for r in sorted(ui.rows, key=lambda r: (not r.alarmed, r.inst.name)):
        i, m = r.inst, r.metrics or {}
        machine = i.machine + (f" ({i.gpu})" if i.gpu else "")
        up = Text(fmt_dur((now - i.created_at).total_seconds())) if i.created_at else NA
        rate = Text(f"{i.price_per_hour:.2f}") if i.price_per_hour is not None else NA
        cred = Text(f"{i.credits_used:.2f}") if i.credits_used is not None else NA
        has_gpu = "gpu_util_percent" in m
        t.add_row(
            Text(i.name, style="bold"), i.org or "(active)", machine,
            Text(i.creator) if i.creator else NA, up, rate, cred,
            fmt_pct(m.get("cpu_percent"), idle_cfg.get("cpu_percent_below")),
            fmt_pct(m.get("ram_percent"), idle_cfg.get("ram_percent_below")),
            fmt_pct(m.get("disk_percent"), warn_above=90),
            fmt_pct(m.get("gpu_util_percent"), idle_cfg.get("gpu_util_percent_below")) if has_gpu else Text("-", style="dim"),
            fmt_pct(m.get("gpu_mem_percent"), idle_cfg.get("gpu_mem_percent_below")) if has_gpu else Text("-", style="dim"),
            status_cell(r, idle_cfg),
        )
    return t


def usage_table(ui: UI, cfg: dict) -> Table:
    t = Table(title="Usage per user", title_justify="left", expand=True, header_style="bold cyan")
    for col, kw in [("User", {}), ("Running", {"justify": "right"}), ("Spent $", {"justify": "right"}),
                    ("Limit $", {"justify": "right"}), ("Left $", {"justify": "right"}),
                    ("Used", {"justify": "right"})]:
        t.add_column(col, **kw)
    running: dict[str, int] = {}
    for r in ui.rows:
        if r.inst.creator:
            running[r.inst.creator] = running.get(r.inst.creator, 0) + 1
    accts = set(ui.usage) | set(running)
    if not accts:
        t.add_row(Text("no usage tracked yet", style="dim"))
    for acct in sorted(accts, key=lambda a: -ui.usage.get(a, 0.0)):
        spent, limit = ui.usage.get(acct, 0.0), account_limit(cfg, acct)
        per_inst = cfg["credits"].get("per_instance_max_usd")
        if limit is None and per_inst is not None and acct not in cfg["credits"]["exempt"]:
            # no account total cap, but each instance is capped: show the worst instance against it
            per_inst = float(per_inst)
            top = ui.top_inst.get(acct, 0.0)
            p = 100 * top / per_inst if per_inst > 0 else 100.0
            style = "bold red" if p >= 100 else "yellow" if p >= cfg["report"]["low_percent"] else "green"
            lim = Text(f"{per_inst:,.2f}/inst")
            left, pct = Text(f"{max(per_inst - top, 0):,.2f}", style=style), Text(f"{p:.0f}%", style=style)
        elif limit is None:
            left, pct, style = NA, NA, "green"
            lim = Text("unlimited", style="dim")
        else:
            p = 100 * spent / limit if limit > 0 else 100.0
            style = "bold red" if p >= 100 else "yellow" if p >= cfg["report"]["low_percent"] else "green"
            lim, left, pct = Text(f"{limit:,.2f}"), Text(f"{max(limit - spent, 0):,.2f}", style=style), Text(f"{p:.0f}%", style=style)
        t.add_row(acct, str(running.get(acct, 0)), Text(f"{spent:,.2f}", style=style), lim, left, pct)
    return t


def alarms_panel(ui: UI, idle_cfg: dict) -> Panel:
    alarmed = [r for r in ui.rows if r.alarmed and not r.error]
    blind = [r for r in ui.rows if r.error]
    if not alarmed and not blind:
        return Panel(Text("no alarms", style="green"), title="Alarms", title_align="left", border_style="green")
    t = Table.grid(padding=(0, 2))
    for r in sorted(alarmed, key=lambda r: -r.idle_minutes):
        ago = fmt_dur(time.time() - r.last_alert) + " ago" if r.last_alert else "-"
        t.add_row(Text("IDLE", style="bold red"), Text(r.inst.name, style="bold"),
                  f"idle {fmt_dur(r.idle_minutes * 60)}", f"last alert {ago}",
                  f"deleted in ~{r.kill_in:.0f}m unless active" if r.kill_in is not None else "check and close")
    for r in blind:
        t.add_row(Text("BLIND", style="bold magenta"), Text(r.inst.name, style="bold"),
                  Text(r.error or "", style="dim", overflow="ellipsis", no_wrap=True), "", "metrics unavailable")
    return Panel(t, title=f"Alarms ({len(alarmed)} idle, {len(blind)} unmonitored)",
                 title_align="left", border_style="red" if alarmed else "magenta")


def enforcement_panel(ui: UI, cfg: dict) -> Panel | None:
    lcfg = cfg["launchable"]
    if not (ui.spend or ui.kills or lcfg["ids"]):
        return None
    on = cfg.get("enforce")
    t = Table.grid(padding=(0, 2))
    for acct, (spent, limit) in sorted(ui.spend.items()):
        over = spent >= limit
        t.add_row(Text("BUDGET", style="bold red" if over else "dim"), acct,
                  Text(f"${spent:,.2f} / ${limit:,.2f}", style="bold red" if over else "green"))
    if lcfg["ids"]:
        t.add_row(Text("LAUNCH", style="dim"), "allowed launchable", ", ".join(map(str, lcfg["ids"])))
    for k in ui.kills[-5:]:
        t.add_row(Text("KILL", style="bold red"), k.name, Text(f"{k.reason} -> {k.result}", overflow="ellipsis"))
    title = "Enforcement (" + ("ON: deletes instances" if on else "OFF: report only") + ")"
    return Panel(t, title=title, title_align="left", border_style="red" if on else "yellow")


def channels_table(adapters: list[AlertAdapter], cfg: dict) -> Table:
    t = Table(title="Alert channels", title_justify="left", expand=True, header_style="bold cyan")
    for c in ("Name", "Type", "Target", "Sent", "Last", "State"):
        t.add_column(c)
    enabled = {a.name: a for a in adapters}
    for name, acfg in cfg["alerts"].items():
        a = enabled.get(name)
        if a is None:
            t.add_row(name, str(acfg.get("type")), "", "", "", Text("disabled", style="dim"))
            continue
        last = fmt_dur(time.time() - a.last_sent) + " ago" if a.last_sent else "-"
        state = Text(f"error: {a.last_error}", style="red") if a.last_error else Text("ok", style="green")
        t.add_row(name, a.kind, a.target(), str(a.sent_count), last, state)
    return t


def render(ui: UI, cfg: dict, adapters: list[AlertAdapter]) -> Group:
    idle = cfg["idle"]
    rules = " ".join(f"{k.replace('_percent_below', '')}<{v:g}%" for k, v in idle.items() if k.endswith("_below") and v is not None)
    if ui.polling:
        status = Text("polling...", style="bold yellow")
    elif ui.next_poll:
        status = Text(f"next poll in {max(0, int(ui.next_poll - time.time()))}s", style="dim")
    else:
        status = Text("")
    head = Text.assemble(
        ("Brev watchdog  ", "bold"),
        (f"every {cfg['interval_seconds']}s | idle = {rules} for {idle['idle_minutes']}m | ", "dim"),
        status,
    )
    bal = "  ".join(f"{o}: ${b:,.2f}" for o, b in ui.balances.items() if b is not None)
    if bal:
        head.append(f"\ncredit balance  {bal}", style="dim")
    parts = [head, instances_table(ui, idle), usage_table(ui, cfg), alarms_panel(ui, idle)]
    ep = enforcement_panel(ui, cfg)
    if ep:
        parts.append(ep)
    parts.append(channels_table(adapters, cfg))
    for e in ui.list_errors:
        parts.append(Text(e, style="red"))
    return Group(*parts)


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-c", "--config", type=Path, default=Path("config.toml"))
    ap.add_argument("--once", action="store_true", help="single poll then exit")
    ap.add_argument("--dry-run", action="store_true",
                    help="collect and print, no alarms, no deletions, ledger not saved")
    ap.add_argument("--report-now", action="store_true",
                    help="send the credits report once right after the first poll (with --dry-run: print it)")
    ap.add_argument("-o", "--org", action="append", metavar="ORG",
                    help="org name or ID to monitor (repeatable); overrides `orgs` in the config")
    ap.add_argument("-p", "--profile", metavar="NAME",
                    help="API key profile: use BREV_API_KEY_<NAME> (env or .env). Default: $BREV_PROFILE, else BREV_API_KEY. "
                         "Each profile has its own state file and history db (<stem>.<name><ext>)")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()
    console = Console()
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(message)s", datefmt="[%X]",
        handlers=[RichHandler(console=console, show_path=False, rich_tracebacks=True)],
    )
    if not shutil.which("brev"):
        log.error("brev CLI not found in PATH")
        return 2
    cfg = load_config(args.config)
    for envf in (args.config.resolve().parent / ".env", Path(".env")):
        if load_dotenv(envf):
            log.debug("loaded %s", envf)
    global API_KEY_MODE
    profile = (args.profile or os.environ.get("BREV_PROFILE") or "").strip()
    if profile:
        var = "BREV_API_KEY_" + "".join(c if c.isalnum() else "_" for c in profile).upper()
        key = os.environ.get(var)
        if not key:
            log.error("profile %r: %s is not set (env or .env)", profile, var)
            return 2
        log.info("profile: %s", profile)
        over = {k.lower(): v for k, v in cfg["profiles"].items()}.get(profile.lower()) or {}
        cfg["credits"].update(over.get("credits", {}))  # profile names match case-insensitively
        if not args.org:
            cfg["orgs"] = []  # the profile's key fixes the org; the config's `orgs` belongs to another key
    else:
        key = os.environ.get("BREV_API_KEY") or cfg.get("api_key")
    if key:  # authenticate the brev CLI (and REST) with the API key: every `brev` subprocess inherits it
        os.environ["BREV_API_KEY"] = key
        API_KEY_MODE = True
        log.info("auth: Brev API key (BREV_API_KEY); org is derived from the key")
    if args.org:
        cfg["orgs"] = args.org
    def profiled(p: str) -> Path:
        path = Path(p).expanduser()
        if profile:
            path = path.with_name(f"{path.stem}.{profile}{path.suffix}")
        return path if path.is_absolute() else args.config.resolve().parent / path

    state_file = profiled(cfg["credits"]["state_file"])
    validate_idle(cfg)
    validate_report(cfg)
    history = None
    if cfg["history"]["enabled"] and not args.dry_run:
        history = History(profiled(cfg["history"]["db_file"]), int(cfg["history"]["retention_days"]))
    ledger = Ledger(state_file, persist=not args.dry_run)
    if cfg["idle"].get("kill_after_minutes") is not None and not cfg["enforce"]:
        log.warning("idle.kill_after_minutes is set but enforce = false: idle instances will only be warned about")
    if cfg["enforce"] and not args.dry_run:
        log.warning("ENFORCEMENT ON: over-budget and non-launchable instances will be DELETED")
    adapters = build_adapters(cfg)
    global PROBE
    PROBE = build_probe(cfg["probe_seconds"])
    if cfg["exec_timeout_seconds"] <= cfg["probe_seconds"] + 10:
        cfg["exec_timeout_seconds"] = cfg["probe_seconds"] + 30  # SSH setup headroom
    states: dict[tuple, State] = {}
    ui = UI(report_now=args.report_now)

    def cycle():
        ui.polling = True
        try:
            poll(cfg, states, adapters, args.dry_run, ui, ledger, history)
        except Exception:  # noqa: BLE001
            log.exception("poll failed")
        ui.polling = False
        ui.next_poll = time.time() + cfg["interval_seconds"]

    if args.once or not console.is_terminal:
        cycle()
        console.print(render(ui, cfg, adapters))
        if args.once:
            return 0
        while True:  # non-tty: plain re-print each cycle
            time.sleep(cfg["interval_seconds"])
            cycle()
            console.print(render(ui, cfg, adapters))

    with Live(get_renderable=lambda: render(ui, cfg, adapters), console=console, refresh_per_second=2):
        while True:
            cycle()
            while time.time() < (ui.next_poll or 0):
                time.sleep(0.5)


if __name__ == "__main__":
    sys.exit(main())
