"""Optional *separate* gateway for an owner's two 3x-ui v3.11.0 panels.

Run one instance of `python -m family.gateway` on a trusted host, not in the
bot's environment. Requires aiohttp. Bind is 127.0.0.1 only. Put an
operator-managed HTTPS reverse proxy in front; restrict access to the bot
host, disable URL/body/header/access logging and caching, and apply request
size/rate/time limits. Never expose a panel's admin API through that proxy.

Required gateway-only environment:
  GW_RU_UPSTREAM_BASE, GW_PL_UPSTREAM_BASE   actual HTTPS panel bases (may
      include a private prefix, no /panel/api); certificate verification on.
  GW_RU_ADMIN_TOKEN, GW_PL_ADMIN_TOKEN       separate native admin bearers.
  GW_RU_SCOPED_TOKEN, GW_PL_SCOPED_TOKEN     independently generated 32+
      character URL-safe bearer secrets. Give ONLY these tokens to the bot.
  GW_RU_INBOUND_IDS (two comma-separated ids); GW_PL_INBOUND_IDS (one id);
  GW_PL_NODE_HOSTS (comma-separated exact trusted PL VLESS hostnames);
  GW_DB_PATH (absolute persistent SQLite path, in a private directory);
  GW_IDENTITY_SECRET (exact same stable 32+ byte secret as the family bot's
      identity_secret, distinct from all four tokens). Only signed synthetic
      identities are accepted. Back up the key; before intentionally changing
      it, revoke the existing grants with the old one.
Optional: GW_PORT (8787), GW_MAX_CLIENTS (20 lifetime identities PER role;
revoked generations still count), subscription dates must be representable in UTC.
Bot panel bases are https://your-gateway.example/ru and /pl. Use dedicated
local inbounds; protect both panel administrators and prohibit other writers
to the sx_ namespace. The ledger must remain on durable private storage.
Back it up with panel state: deleting it intentionally does NOT adopt existing
panel clients. An interrupted or inconclusive creation is blocked until the
owner reconciles the ledger and panels. No origin switching, endpoint
discovery, live panel setup, routing changes or deletion is implemented here.

Security boundary: a scoped token controls all gateway-owned family clients
for its role, not a single Telegram user. The trusted bot chooses the initial
RU/PL pair; the gateway verifies the actual PL link and pins a one-to-one
pair. Telegram authentication/entitlements are the bot's responsibility.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import sqlite3
import time
import uuid
from dataclasses import dataclass
from urllib.parse import urlsplit

import aiohttp
from aiohttp import web

EMAIL = r"sx_[0-9a-f]{32}"
UID = r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"
COMMENT = "stealthx-family-v1"
PL_REMARK = "🇵🇱 Польша"
FIELDS = {"email", "id", "subId", "comment", "enable", "expiryTime"}
EXTRA = {"flow", "security", "limitIp", "limitHwid", "totalGB", "group",
         "clientHostRuleIds", "trafficReset", "trafficResetDay"}
LINK_FIELDS = {"kind", "value", "enable", "expiryTime", "remark"}
MAX_BODY = 16384
MISSING = {"success": False, "msg": "(record not found)", "obj": None}


class Problem(Exception):
    def __init__(self, status=400):
        self.status = status


def ok(obj=None):
    return {"success": True, "msg": "", "obj": obj}


def same(a, b):
    # JSON equality without conflating True and 1.
    return json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)


def check(test, status=400):
    if not test:
        raise Problem(status)


def digest(s):
    return hashlib.sha256(s.encode("ascii")).hexdigest()


def match(pattern, s):
    return type(s) is str and bool(re.fullmatch(pattern, s, re.ASCII))


def check_json(body):
    def unique(items):
        d = dict(items)
        check(len(d) == len(items))
        return d
    def invalid(_):
        raise Problem()
    try:
        return json.loads(body.decode("utf-8"), object_pairs_hook=unique, parse_constant=invalid)
    except (UnicodeError, ValueError, RecursionError):
        raise Problem() from None


@dataclass(frozen=True, repr=False)
class Panel:
    base: str
    admin: str
    scoped: str
    ids: tuple


class Gateway:
    def __init__(self, panels, hosts, database, *, identity_secret, max_clients=20, max_days=None, upstream=None, ru_extra_id=None):
        check(set(panels) == {"ru", "pl"} and type(max_clients) is int and 1 <= max_clients <= 1000
              and (max_days is None or (type(max_days) is int and max_days > 0)), 500)
        secrets = []
        for role, p in panels.items():
            u = urlsplit(p.base)
            check(u.scheme == "https" and u.hostname and u.username is None and u.password is None
                  and not u.query and not u.fragment and u.port != 0
                  and match(r"https://[A-Za-z0-9.\[\]:_-]+(?:/[A-Za-z0-9_.~-]+)*/?", p.base)
                  and all(s not in {".", ".."} for s in u.path.split("/"))
                  and "/panel/api" not in u.path, 500)
            check(match(r"[!-~]{16,2048}", p.admin) and match(r"[A-Za-z0-9_=-]{32,512}", p.scoped)
                  and len(p.ids) == len(set(p.ids)) == (2 if role == "ru" else 1)
                  and all(type(i) is int and i > 0 for i in p.ids), 500)
            secrets.extend([p.scoped, p.admin])
        check(isinstance(identity_secret, str) and len(identity_secret.encode()) >= 32
              and identity_secret not in secrets, 500)
        check(ru_extra_id is None or (type(ru_extra_id) is int and ru_extra_id > 0
              and ru_extra_id not in panels["ru"].ids), 500)
        self.ru_extra_id = ru_extra_id
        self.key = identity_secret.encode()
        check(len(set(secrets)) == 4 and len({p.base.rstrip('/') for p in panels.values()}) == 2, 500)
        check(hosts and all(match(r"[a-z0-9][a-z0-9.-]*", h) and ".." not in h for h in hosts), 500)
        self.panels, self.hosts, self.cap, self.days = panels, frozenset(hosts), max_clients, max_days
        self.db = sqlite3.connect(database)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS owned (
          role TEXT NOT NULL, email TEXT NOT NULL, uid TEXT NOT NULL UNIQUE,
          sub TEXT NOT NULL UNIQUE, ready INTEGER NOT NULL DEFAULT 0,
          PRIMARY KEY(role,email));
        CREATE TABLE IF NOT EXISTS pairs (ru TEXT PRIMARY KEY, pl TEXT NOT NULL UNIQUE);
        """)
        # Legacy ledgers are base-only; new membership is explicit and durable.
        columns = {r[1] for r in self.db.execute("PRAGMA table_info(owned)")}
        with self.db:
            if "extra_id" not in columns:
                self.db.execute("ALTER TABLE owned ADD COLUMN extra_id INTEGER")
            if "upgrade_fingerprint" not in columns:
                self.db.execute("ALTER TABLE owned ADD COLUMN upgrade_fingerprint TEXT")
        check(not self.db.execute("SELECT 1 FROM owned WHERE extra_id IS NOT NULL AND "
              "(role<>'ru' OR extra_id<>? OR ? IS NULL) LIMIT 1",
              (ru_extra_id,ru_extra_id)).fetchone(), 500)
        self.lock = asyncio.Lock()  # one process only; serializes read-check-write
        self.upstream = upstream or self._native
        self.session = None

    async def close(self):
        if self.session is not None:
            await self.session.close()
        self.db.close()

    async def _native(self, role, method, path, body=None):
        p = self.panels[role]
        if self.session is None:
            self.session = aiohttp.ClientSession(trust_env=False, cookie_jar=aiohttp.DummyCookieJar(),
                timeout=aiohttp.ClientTimeout(total=7), auto_decompress=False)
        try:
            async with self.session.request(method, p.base.rstrip("/") + "/panel/api/clients/" + path,
                headers={"Authorization": "Bearer " + p.admin, "Accept-Encoding": "identity"}, json=body,
                allow_redirects=False, ssl=True) as resp:
                check(resp.status == 200 and resp.headers.get("Content-Encoding","identity") == "identity", 502)
                buf = bytearray()
                async for part in resp.content.iter_chunked(8192):
                    buf.extend(part)
                    check(len(buf) <= 65536, 502)
                return json.loads(buf)
        except (aiohttp.ClientError, OSError, TimeoutError, ValueError, RecursionError):
            raise Problem(502) from None

    async def _api(self, role, method, path, body=None, *, missing=False):
        result = await self.upstream(role, method, path, body)
        check(isinstance(result, dict) and type(result.get("success")) is bool, 502)
        if not result["success"]:
            if missing and str(result.get("msg","")).endswith("(record not found)"):
                return None
            raise Problem(502)
        check("obj" in result and not (isinstance(result["obj"], dict) and result["obj"].get("nodePending")), 502)
        if missing:
            check(isinstance(result["obj"], dict), 502)
        return result["obj"]

    def row(self, role, email):
        return self.db.execute("SELECT * FROM owned WHERE role=? AND email=?", (role, email)).fetchone()

    @staticmethod
    def identity(c):
        return (isinstance(c, dict) and match(EMAIL, c.get("email")) and match(UID, c.get("id"))
                and match(r"[0-9a-f]{64}", c.get("subId")) and c.get("comment") == COMMENT
                and type(c.get("enable")) is bool and type(c.get("expiryTime")) is int)

    def credentials_match(self, role, c):
        # The bot derives its opaque email from a stable grant reference; the
        # gateway needs no Telegram IDs and never trusts a caller-supplied key.
        def derive(label):
            msg = ("family-v1\0"+role+"\0"+label+"\0"+c["email"]).encode()
            return hmac.digest(self.key, msg, "sha256")
        return (hmac.compare_digest(c["id"], str(uuid.UUID(bytes=derive("vless")[:16], version=4)))
                and hmac.compare_digest(c["subId"], derive("sub").hex()))

    def valid_time(self, ms):
        now = int(time.time() * 1000)
        return type(ms) is int and (now < ms <= 253402214399000
                and (self.days is None or ms <= now + self.days * 86400000))

    def ids_match(self, role, ids, extra_id=None, *, upgrading=False):
        if not isinstance(ids, list) or not all(type(i) is int for i in ids):
            return False
        base = sorted(self.panels[role].ids)
        if extra_id is None:
            return sorted(ids) == base
        return (role == "ru" and extra_id == self.ru_extra_id and
                (sorted(ids) == sorted([*base, extra_id]) or
                 (upgrading and sorted(ids) == base)))

    def profile_extra(self, role, ids):
        if self.ids_match(role,ids):
            return None
        check(self.ru_extra_id is not None and
              self.ids_match(role,ids,self.ru_extra_id))
        return self.ru_extra_id

    @staticmethod
    def fingerprint(obj):
        data = {"client":obj["client"], "externalLinks":obj["externalLinks"]}
        return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",",":")).encode()).hexdigest()

    def uri(self, value, role):
        try:
            check(type(value) is str and len(value) <= 8192 and not any(ord(c) < 32 or ord(c) == 127 for c in value))
            p = urlsplit(value)
            check(p.scheme == "vless" and match(UID, p.username) and p.password is None and p.hostname
                  and p.port and "\\" not in value and (role != "pl" or p.hostname in self.hosts))
            return digest(p.username)
        except (TypeError, ValueError, UnicodeError):
            raise Problem() from None

    def linked(self, row, external):
        check(isinstance(external, list) and len(external) <= (1 if row["role"] == "ru" else 0), 409)
        out = []
        for e in external:
            check(isinstance(e, dict) and LINK_FIELDS <= e.keys() and e["remark"] == PL_REMARK
                  and e["kind"] == "link" and e["enable"] is True and type(e["expiryTime"]) is int, 409)
            pl_uid = self.uri(e["value"], "pl")
            check(self.db.execute("SELECT 1 FROM pairs p JOIN owned o ON o.email=p.pl AND o.role='pl' "
                "WHERE p.ru=? AND o.uid=? AND o.ready=1", (row["email"], pl_uid)).fetchone(), 409)
            out.append({k:e[k] for k in LINK_FIELDS})
        return out

    async def owned(self, row, *, after_creation=False):
        check(row and (row["ready"] or after_creation), 409)
        obj = await self._api(row["role"], "GET", "get/" + row["email"], missing=True)
        check(isinstance(obj, dict) and isinstance(obj.get("client"),dict), 409)
        c = dict(obj["client"])
        c["id"] = c.get("uuid")
        check(self.identity(c) and self.credentials_match(row["role"],c) and c["email"] == row["email"] and digest(c["id"]) == row["uid"]
              and digest(c["subId"]) == row["sub"] and self.ids_match(row["role"],
              obj.get("inboundIds"), row["extra_id"], upgrading=bool(row["upgrade_fingerprint"])), 409)
        safe = {k:c[k] for k in (FIELDS | EXTRA) - {"id"} if k in c}
        safe["uuid"] = c["id"]
        return {"client":safe, "inboundIds":obj["inboundIds"], "externalLinks":self.linked(row, obj.get("externalLinks")),
                "profileUpgradePending":bool(row["upgrade_fingerprint"])}

    async def links(self, row):
        obj = await self.owned(row)
        values = await self._api(row["role"],"GET","links/" + row["email"])
        check(isinstance(values,list) and len(values)==len(obj["inboundIds"])
              and all(self.uri(s,row["role"])==row["uid"] for s in values)
              and len({s.partition("#")[0] for s in values})==len(values), 409)
        return values

    async def add(self, role, b):
        check(isinstance(b,dict) and set(b)=={"client","inboundIds"})
        extra_id = self.profile_extra(role,b["inboundIds"])
        c = b["client"]
        check(self.identity(c) and self.credentials_match(role,c) and set(c)==FIELDS and not c["enable"] and self.valid_time(c["expiryTime"]))
        email = c["email"]
        check(not self.row(role,email), 409)
        check(self.db.execute("SELECT count(*) FROM owned WHERE role=?", (role,)).fetchone()[0] < self.cap, 409)
        # Never adopt an existing native record, even if its marker looks right.
        check(await self._api(role,"GET","get/"+email,missing=True) is None, 409)
        try:
            with self.db:
                self.db.execute("INSERT INTO owned(role,email,uid,sub,extra_id) VALUES (?,?,?,?,?)",
                                (role,email,digest(c["id"]),digest(c["subId"]),extra_id))
        except sqlite3.IntegrityError:
            raise Problem(409) from None
        # A transport error leaves ready=0; no automatic adoption or replay.
        await self._api(role,"POST","add",b)
        obj = await self.owned(self.row(role,email), after_creation=True)
        check(obj["client"]["enable"] is False and obj["client"]["expiryTime"] == c["expiryTime"]
              and not obj["externalLinks"], 409)
        with self.db:
            self.db.execute("UPDATE owned SET ready=1 WHERE role=? AND email=?", (role,email))
        return ok()

    async def expand(self, row, b, obj):
        # A scoped, identity-checked, READY existing client only. Never accept
        # an inbound ID, expiry change, or policy body from the caller here.
        check(row["role"]=="ru" and self.ru_extra_id is not None and
              isinstance(b,dict) and set(b)=={"expiryTime","enable"} and
              type(b["expiryTime"]) is int and type(b["enable"]) is bool and
              obj["client"]["enable"] is b["enable"] and
              obj["client"]["expiryTime"]==b["expiryTime"] and
              self.valid_time(b["expiryTime"]), 409)
        email = row["email"]
        before = self.fingerprint(obj)
        if row["extra_id"] is None:
            check(self.ids_match("ru",obj["inboundIds"]), 409)
            with self.db:
                self.db.execute("UPDATE owned SET extra_id=?,upgrade_fingerprint=? WHERE role='ru' AND email=?",
                                (self.ru_extra_id,before,email))
        elif row["upgrade_fingerprint"] is None:
            # Already completed. Readback in owned() verified exact membership.
            return ok()
        else:
            check(row["upgrade_fingerprint"]==before,409)
        # On timeout/crash the durable marker permits safe readback of either
        # exact state. Retry only after verifying unchanged identity/policy.
        if self.ids_match("ru",obj["inboundIds"]):
            await self._api("ru","POST",email+"/attach",{"inboundIds":[self.ru_extra_id]})
        live = await self.owned(self.row("ru",email))
        check(self.ids_match("ru",live["inboundIds"],self.ru_extra_id) and
              self.fingerprint(live)==before, 409)
        with self.db:
            self.db.execute("UPDATE owned SET upgrade_fingerprint=NULL WHERE role='ru' AND email=?",(email,))
        return ok()

    async def external(self, row, b):
        check(isinstance(b,dict) and set(b)=={"externalLinks"} and isinstance(b["externalLinks"],list)
              and len(b["externalLinks"]) <= 1)
        if b["externalLinks"]:
            e = b["externalLinks"][0]
            check(isinstance(e,dict) and set(e)==LINK_FIELDS and e["kind"]=="link"
                  and e["enable"] is True and e["remark"]==PL_REMARK and self.valid_time(e["expiryTime"]))
            uid = self.uri(e["value"],"pl")
            pl = self.db.execute("SELECT * FROM owned WHERE role='pl' AND ready=1 AND uid=?", (uid,)).fetchone()
            check(pl is not None, 403)
            live = (await self.owned(pl))["client"]
            check(live["enable"] is True and live["expiryTime"]==e["expiryTime"]
                  and e["value"] in await self.links(pl), 409)
            with self.db:
                self.db.execute("INSERT OR IGNORE INTO pairs(ru,pl) VALUES(?,?)", (row["email"], pl["email"]))
                check(self.db.execute("SELECT 1 FROM pairs WHERE ru=? AND pl=?",
                                      (row["email"],pl["email"])).fetchone(), 409)
        await self._api("ru","POST",row["email"]+"/externalLinks",b)
        return ok()

    def authorize(self, role, auth):
        check(role in self.panels and type(auth) is str and auth.isascii()
              and hmac.compare_digest(auth, "Bearer " + self.panels[role].scoped), 403)

    async def handle(self, role, method, path, auth, raw=b""):
        self.authorize(role, auth)
        allowed = {"GET":rf"(get|links)/({EMAIL})", "POST":rf"(add|update/({EMAIL})|({EMAIL})/(externalLinks|expandProfile))"}
        check(method in allowed and match(allowed[method],path), 404)
        check(not path.endswith(("/externalLinks","/expandProfile")) or role=="ru", 403)
        check(len(raw) <= MAX_BODY, 413)
        check((method=="POST") == bool(raw))
        b = check_json(raw) if raw else None
        async with self.lock:
            if path=="add":
                return await self.add(role,b)
            email = path.split("/")[0 if path.endswith(("/externalLinks","/expandProfile")) else 1]
            row = self.row(role,email)
            if path.startswith("get/") and row is None:
                return dict(MISSING)
            check(row is not None, 403)
            if path.startswith("links/"):
                return ok(await self.links(row))
            obj = await self.owned(row)
            if path.startswith("get/"):
                return ok(obj)
            if path.endswith("/expandProfile"):
                return await self.expand(row,b,obj)
            if path.endswith("/externalLinks"):
                check(not row["upgrade_fingerprint"] or b=={"externalLinks":[]},409)
                return await self.external(row,b)
            c = obj["client"]
            # Revocation must remain possible in the ambiguous migration state.
            check(not row["upgrade_fingerprint"] or (isinstance(b,dict) and b.get("enable") is False),409)
            check(self.identity(b) and set(b)==FIELDS | (EXTRA & c.keys()) and b["email"]==email
                  and b["id"]==c["uuid"] and b["subId"]==c["subId"]
                  and all(same(v,b[k]) for k,v in c.items() if k in EXTRA)
                  and (self.valid_time(b["expiryTime"]) or (b["enable"] is False and b["expiryTime"]==c["expiryTime"])))
            await self._api(role,method,path,b)
            return ok()


def application(g):
    async def dispatch(req):
        try:
            # Raw path prevents encoded separators, dot segments and any query.
            m = re.fullmatch(r"/(ru|pl)/panel/api/clients/([a-zA-Z0-9_/]+)", req.raw_path)
            check(m, 404)
            roles = req.headers.getall("Authorization", [])
            check(len(roles)==1, 403)
            role, path = m.groups()
            g.authorize(role,roles[0])  # before body read
            check(not req.headers.get("Content-Encoding") and (req.method!="POST" or req.content_type=="application/json"), 415)
            raw = await req.read()
            output = await g.handle(role,req.method,path,roles[0],raw)
            status = 200
        except web.HTTPRequestEntityTooLarge:
            output, status = {"success":False,"msg":"request too large"}, 413
        except Problem as ex:
            output, status = {"success":False,"msg":"operation refused"}, ex.status
        except Exception:
            output, status = {"success":False,"msg":"gateway unavailable"}, 503
        return web.json_response(output, status=status, headers={"Cache-Control":"no-store", "X-Content-Type-Options":"nosniff"})
    app = web.Application(client_max_size=MAX_BODY + 1, handler_args={"auto_decompress":False})
    email = "{email:" + EMAIL + "}"
    for role in ("ru", "pl"):
        prefix = "/" + role + "/panel/api/clients/"
        for op in ("get/", "links/"):
            app.router.add_route("GET", prefix + op + email, dispatch)
        app.router.add_route("POST", prefix + "add", dispatch)
        app.router.add_route("POST", prefix + "update/" + email, dispatch)
        if role=="ru":
            app.router.add_route("POST", prefix + email + "/externalLinks", dispatch)
            app.router.add_route("POST", prefix + email + "/expandProfile", dispatch)
    async def close(_):
        await g.close()
    app.on_cleanup.append(close)
    return app


def main():
    os.umask(0o077)
    try:
        def panel(key):
            return Panel(os.environ[key+"_UPSTREAM_BASE"],os.environ[key+"_ADMIN_TOKEN"],os.environ[key+"_SCOPED_TOKEN"],
                         tuple(int(i.strip()) for i in os.environ[key+"_INBOUND_IDS"].split(",")))
        db = os.environ["GW_DB_PATH"]
        check(os.path.isabs(db), 500)
        g = Gateway({"ru":panel("GW_RU"), "pl":panel("GW_PL")},
            {h.strip().lower() for h in os.environ["GW_PL_NODE_HOSTS"].split(",")}, db,
            identity_secret=os.environ["GW_IDENTITY_SECRET"],
            max_clients=int(os.environ.get("GW_MAX_CLIENTS","20")),
            ru_extra_id=int(os.environ["GW_RU_EXTRA_INBOUND_ID"]) if os.environ.get("GW_RU_EXTRA_INBOUND_ID") else None)
        port = int(os.environ.get("GW_PORT","8787"))
        check(1 <= port <= 65535)
    except (Problem,KeyError,ValueError,OSError,sqlite3.Error):
        raise SystemExit("Invalid gateway configuration or inaccessible private ledger.") from None
    # Malformed HTTP can include raw request lines in aiohttp's parser logs.
    logging.getLogger("aiohttp.server").disabled = True
    web.run_app(application(g),host="127.0.0.1",port=port,access_log=None,print=None)


if __name__ == "__main__":
    main()
