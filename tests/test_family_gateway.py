"""Offline gateway/adapter contract and access control tests. No socket calls."""
import asyncio
import copy
import json
import hmac
import tempfile
import time
import unittest
import uuid
from datetime import datetime, timezone, timedelta
from pathlib import Path
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

from aiohttp.test_utils import make_mocked_request

from family.gateway import Gateway, Panel, Problem, application, ok, MISSING, COMMENT, PL_REMARK
from family.provider import FamilyProvider, PanelConfig


class Native:
    def __init__(self):
        self.rows, self.calls = {}, []
        self.timeout_on_add = False

    async def __call__(self, r, method, path, body=None):
        self.calls.append((r,method,path))
        if path=="add":
            c = copy.deepcopy(body["client"])
            email = c["email"]
            c["uuid"] = c.pop("id")
            c["id"] = 17  # integer PK from native API, must not become VLESS identity
            c["limitIp"] = 0
            self.rows[r,email] = dict(client=c, inboundIds=body["inboundIds"], externalLinks=[])
            if self.timeout_on_add:
                raise Problem(502)
            return ok()
        if path.endswith("/externalLinks"):
            self.rows[r,path.split("/")[0]]["externalLinks"] = copy.deepcopy(body["externalLinks"])
            return ok()
        op,email = path.split("/")
        row = self.rows.get((r,email))
        if op=="get":
            return ok(copy.deepcopy(row)) if row else MISSING
        if op=="links":
            return ok([f'vless://{row["client"]["uuid"]}@{r}.example:{440+i}?security=reality#Node'
                      for i in row["inboundIds"]])
        if op=="update":
            for k,v in body.items():
                row["client"]["uuid" if k=="id" else k] = v
            return ok()
        raise AssertionError("Unexpected upstream operation")


class GatewayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.panels = {k:Panel(f"https://{k}.example/ui", k+"a"*32, k+"b"*32, ids)
                       for k,ids in (("ru",(1,2)),("pl",(3,)))}
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.native = Native()
        self.g = Gateway(self.panels, {"pl.example"}, str(Path(self.tmp.name)/"registry.db"),
                         identity_secret="x"*40, max_clients=2, max_days=5, upstream=self.native)
        self.addAsyncCleanup(self.g.close)
        self.end = int(time.time()*1000)+86400000

    def c(self, idx, role="ru"):
        # Synthetic HMAC identities; independent implementation of the contract.
        email = f"sx_{idx:032x}"
        def derive(label):
            return hmac.new(b"x"*40, "\0".join(("family-v1",role,label,email)).encode(), "sha256").digest()
        return dict(email=email, id=str(uuid.UUID(bytes=derive("vless")[:16],version=4)),subId=derive("sub").hex(),
                    comment=COMMENT,enable=False,expiryTime=self.end)

    def auth(self, r):
        return "Bearer " + self.panels[r].scoped

    async def post(self,r,path,data):
        return await self.g.handle(r,"POST",path,self.auth(r),json.dumps(data).encode())

    async def add(self,r,c):
        await self.post(r,"add",dict(client=c,inboundIds=list(self.panels[r].ids)))

    async def test_complete_provider_issue_revoke(self):
        p = FamilyProvider(*[PanelConfig("https://gateway.example/"+r,self.panels[r].scoped,self.panels[r].ids) for r in ("ru","pl")],
            subscription_url_template="https://subscription.example/s/{sub_id}",
            subscription_hosts=("subscription.example",),pl_node_hosts=("pl.example",),identity_secret="x"*40)
        await self._provider_run(p)
        await p.close()

    async def _provider_run(self,p):
        async def offline(method,url,token=None,body=None):
            path = urlsplit(url).path.strip("/")
            if token is None:
                rows = [(r,email) for (r,email),obj in self.native.rows.items() if r=="ru" and obj["client"]["enable"]
                        and path.split("/")[-1] == obj["client"]["subId"]]
                self.assertEqual(len(rows),1)
                r,email = rows[0]
                local = (await self.native(r,"GET","links/"+email))["obj"]
                partner = self.native.rows[r,email]["externalLinks"][0]["value"]
                return "\n".join(local+[partner]).encode()
            r,prefix,rel = path.partition("/panel/api/clients/")
            self.assertTrue(prefix)
            data = (json.dumps(body).encode() if body is not None else b"")
            return json.dumps(await self.g.handle(r,method,rel,"Bearer "+token,data)).encode()
        p._http = offline
        when = datetime.now(timezone.utc)+timedelta(days=1)
        u1 = await p.issue("family-one/v1",when)
        self.assertEqual(u1, await p.issue("family-one/v1",when))
        u2 = await p.issue("family-two/v1",when)
        self.assertNotEqual(u1,u2)
        await p.revoke("family-one/v1")
        self.assertFalse(self.native.rows["ru",p._identity("ru","family-one/v1")["email"]]["client"]["enable"])
        self.assertTrue(self.native.rows["ru",p._identity("ru","family-two/v1")["email"]]["client"]["enable"])

    async def test_only_exact_path_and_role(self):
        email = self.c(1)["email"]
        for method,path,auth in [
            ("GET","get/"+email,"Bearer wrong"),
            ("GET","get/"+email,self.auth("pl")),
            ("GET","get/"+email,"Bearer "+self.panels["ru"].admin),
            ("GET","list",self.auth("ru")),("HEAD","get/"+email,self.auth("ru")),
            ("DELETE","del/"+email,self.auth("ru")),("POST","add?extra=1",self.auth("ru")),
            ("GET","get/%2f"+email,self.auth("ru")),("GET","get/legacy",self.auth("ru"))]:
            with self.subTest(path=path,method=method), self.assertRaises(Problem):
                await self.g.handle("ru",method,path,auth)
        with self.assertRaises(Problem):
            await self.post("pl", email+"/externalLinks",{"externalLinks":[]})
        self.assertEqual(self.native.calls, [])

    async def test_no_legacy_adoption_or_identity_disclosure(self):
        c = self.c(2)
        await self.native("ru","POST","add",{"client":c,"inboundIds":[1,2]})
        self.native.calls.clear()
        e = c["email"]
        self.assertEqual(await self.g.handle("ru","GET","get/"+e,self.auth("ru")),MISSING)
        for method,path,raw in [("GET","links/"+e,b""),("POST","update/"+e,b"{}")]:
            with self.assertRaises(Problem):
                await self.g.handle("ru",method,path,self.auth("ru"),raw)
        self.assertFalse(self.native.calls)
        with self.assertRaises(Problem):
            await self.add("ru",c)
        self.assertEqual(self.native.calls,[("ru","GET","get/"+e)])

    async def test_rejects_malformed_and_oversized(self):
        for raw in [b"{}",b'{"client":1,"client":3}',b"[]"*10000,b'{"n":NaN}',b"[broken",b"",b"\xff"]:
            with self.assertRaises(Problem):
                await self.g.handle("ru","POST","add",self.auth("ru"),raw)
        for k,v in [("id","bad"),("id",str(uuid.uuid1())),("subId","0"*8),("comment","other"),("email","admin"),
                    ("expiryTime",0),("expiryTime",self.end+7*86400000),("enable",1),("enable",True),("flow","custom")]:
            with self.subTest(field=k),self.assertRaises(Problem):
                await self.add("ru",{**self.c(1),k:v})
        for ids in [[2],[1,1],[True,2],[1,2,5]]:
            with self.assertRaises(Problem):
                await self.post("ru","add",dict(client=self.c(1),inboundIds=ids))
        self.assertFalse(self.native.calls)

    async def test_refuses_foreign_credentials_even_if_well_formed(self):
        c, other = self.c(4), self.c(99)
        for spoof in [dict(c,id=other["id"]),dict(c,subId=other["subId"]),dict(c,email=other["email"]),self.c(4,"pl")]:
            with self.assertRaises(Problem):
                await self.add("ru",spoof)
        self.assertFalse(self.native.calls)

    async def test_checks_native_ownership_before_updates_and_links(self):
        c = self.c(11)
        await self.add("ru",c)
        row = self.native.rows["ru",c["email"]]
        for field,corrupt in [("comment","manual"),("uuid",self.c(99)["id"]),("subId","f"*64),("email",self.c(33)["email"])]:
            old = row["client"][field]
            row["client"][field] = corrupt
            for method,path,raw in [("GET","links/",b""),("POST","update/",b"{}")]:
                with self.assertRaises(Problem):
                    await self.g.handle("ru",method,path+c["email"],self.auth("ru"),raw)
            row["client"][field] = old
        row["inboundIds"] = [1,8]
        with self.assertRaises(Problem):
            await self.post("ru",c["email"]+"/externalLinks",{"externalLinks":[]})
        self.assertFalse(any(path.startswith(("update/","links/")) or path.endswith("externalLinks") for _,_,path in self.native.calls))

    async def test_update_cannot_mutate_policy_uuid_or_extend_beyond_cap(self):
        c = self.c(1)
        await self.add("ru",c)
        fixed = {**c,"limitIp":0}
        for change in [{"limitIp":1},{"limitIp":False},{"flow":"xtls-rprx-vision"},{"unknown":1},{"subId":"c"*64},
                       {"id":self.c(2)["id"]},{"enable":True,"expiryTime":0}]:
            with self.assertRaises(Problem):
                await self.post("ru","update/"+c["email"],{**fixed,**change})
        self.native.rows["ru",c["email"]]["client"]["expiryTime"] = 10
        await self.post("ru","update/"+c["email"],{**fixed,"expiryTime":10,"enable":False})

    async def test_external_only_real_owned_pl_node_and_no_rebinding(self):
        ru,pl,ru2 = self.c(1),self.c(2,"pl"),self.c(3)
        await self.add("ru",ru)
        await self.add("ru",ru2)
        await self.add("pl",pl)
        await self.post("pl","update/"+pl["email"],dict(pl,enable=True,limitIp=0))
        url, = (await self.g.handle("pl","GET","links/"+pl["email"],self.auth("pl")))["obj"]
        entry = dict(kind="link",value=url,enable=True,expiryTime=self.end,remark=PL_REMARK)
        for change in [{"kind":"url"},{"url":"https://other.invalid"},{"value":url.replace("pl.example","elsewhere.example")},
                       {"value":url.replace(":443",":8080")},{"value":url.replace(pl["id"],self.c(4)["id"])}]:
            with self.assertRaises(Problem):
                await self.post("ru",ru["email"]+"/externalLinks",{"externalLinks":[dict(entry,**change)]})
        await self.post("ru",ru["email"]+"/externalLinks",{"externalLinks":[entry]})
        await self.post("ru",ru["email"]+"/externalLinks",{"externalLinks":[]})
        with self.assertRaises(Problem):
            await self.post("ru",ru2["email"]+"/externalLinks",{"externalLinks":[entry]})

    async def test_cap_and_ambiguous_add_fail_closed(self):
        self.native.timeout_on_add=True
        c=self.c(1)
        with self.assertRaises(Problem):
            await self.add("ru",c)
        self.native.timeout_on_add=False
        for method,path in [("GET","get/"),("GET","links/")]:
            with self.assertRaises(Problem):
                await self.g.handle("ru",method,path+c["email"],self.auth("ru"))
        with self.assertRaises(Problem):
            await self.add("ru",c)
        await self.add("ru",self.c(2))
        with self.assertRaises(Problem):
            await self.add("ru",self.c(3))

    async def test_web_handler_no_network(self):
        app=application(self.g)
        e=self.c(1)["email"]
        for method,path,headers,raw,status in [
          ("GET","/ru/panel/api/clients/get/"+e,{},b"",403),
          ("GET","/pl/panel/api/clients/get/"+e,{"Authorization":self.auth("ru")},b"",403),
          ("GET","/ru/panel/api/clients/get/"+e+"?q=1",{"Authorization":self.auth("ru")},b"",404),
          ("GET","/ru/panel/api/clients/get/"+e,{"Authorization":self.auth("ru")},b"",200),
          ("POST","/ru/panel/api/clients/add",{"Authorization":self.auth("ru")},b"{}",415),
          ("POST","/ru/panel/api/clients/add",{"Authorization":self.auth("ru"),"Content-Type":"application/json"},b"{}",400)]:
            req=make_mocked_request(method,path,headers=headers)
            req.read=AsyncMock(return_value=raw)
            route=await app.router.resolve(req)
            response=await route.handler(req)
            self.assertEqual(response.status,status)
            self.assertEqual(response.headers["Cache-Control"],"no-store")
        self.assertFalse(self.native.calls)

    async def test_no_shared_tokens_or_plaintext_upstream(self):
        for bad in [Panel("http://server.invalid", "a"*32,"b"*32,(2,)),
                    Panel("https://server.invalid","a"*32,self.panels["ru"].scoped,(3,))]:
            with self.assertRaises(Problem):
                Gateway(dict(self.panels,pl=bad),{"pl.example"},":memory:",identity_secret="x"*40)


if __name__ == "__main__":
    unittest.main()
