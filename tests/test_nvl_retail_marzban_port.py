import unittest
import httpx

from nvl_retail_marzban_port import (
    HttpxMarzbanTransport, HttpResult, MarzbanRetailPort,
)


class FakeTransport:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    async def request(self, method, path, *, json_data=None):
        self.calls.append((method, path, json_data))
        result = self.responses.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


class PortTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_exact_authenticated_404_is_absent(self):
        cases = [
            (HttpResult(404, {"detail": "User not found"}), "ABSENT"),
            (HttpResult(404, {"detail": "Not Found"}), "UNKNOWN"),
            (HttpResult(401, {"detail": "User not found"}), "UNKNOWN"),
            (HttpResult(503), "UNKNOWN"), (HttpResult(None), "UNKNOWN"),
            (TimeoutError("secret"), "UNKNOWN"),
            (HttpResult(200, {"username":"retail_test"}), "PRESENT"),
            (HttpResult(200, {"username":"other"}), "UNKNOWN"),
        ]
        for reply, expected in cases:
            with self.subTest(expected=expected):
                t = FakeTransport(reply)
                self.assertEqual((await MarzbanRetailPort("mb:test", t).read("retail_test")).kind, expected)
                self.assertEqual(t.calls, [("GET","/api/user/retail_test",None)])

    async def test_create_selected_inbounds_and_single_write(self):
        t = FakeTransport(HttpResult(200, {"vless":[{"tag":"a"},{"tag":"b"}]}),
                          HttpResult(201, {"username":"retail_test","inbounds":{"vless":["a"]},"proxies":{"vless":{}}}))
        p = MarzbanRetailPort("mb:test", t)
        self.assertTrue(await p.create("retail_test", data_limit_bytes=0, expire=1800000000,
            selected_inbound_tags=["a"], reset_strategy="no_reset",status="active",note="IP_LIMIT:2"))
        self.assertEqual(t.calls, [
            ("GET","/api/inbounds",None),
            ("POST","/api/user",dict(username="retail_test",proxies={"vless":{}},
                inbounds={"vless":["a"]},data_limit=0,expire=1800000000,status="active",
                data_limit_reset_strategy="no_reset",note="IP_LIMIT:2"))
        ])

    async def test_catalog_and_multiple_protocols(self):
        catalog={"vless":[{"tag":"a"}],"vmess":[{"tag":"b"}],"trojan":[{"tag":"c"}],"shadowsocks":[{"tag":"d"}]}
        groups={k:[v[0]["tag"]] for k,v in catalog.items()}
        t=FakeTransport(HttpResult(200,catalog),HttpResult(200,catalog),
            HttpResult(201,dict(username="retail_test",inbounds=groups,proxies={k:{} for k in groups})))
        p=MarzbanRetailPort("mb:test",t)
        self.assertEqual(await p.list_inbounds(),{"a":"vless","b":"vmess","c":"trojan","d":"shadowsocks"})
        self.assertTrue(await p.create("retail_test",data_limit_bytes=1024,expire=0,
            selected_inbound_tags=["a","b","c","d"],reset_strategy="no_reset",status="active",note=""))
        self.assertEqual(t.calls[-1][2]["inbounds"],groups)

    async def test_create_rejects_mismatched_protocols_and_records_safe_code(self):
        t=FakeTransport(HttpResult(200,{"vless":[{"tag":"a"}],"vmess":[{"tag":"b"}]}),
            HttpResult(201,dict(username="retail_test",inbounds={"vless":["a"],"vmess":["b"]},proxies={"vless":{}})))
        p=MarzbanRetailPort("mb:test",t)
        self.assertFalse(await p.create("retail_test",data_limit_bytes=1024,expire=0,
            selected_inbound_tags=["a","b"],reset_strategy="no_reset",status="active",note=""))
        self.assertEqual(p.last_create_reason,"PROTOCOL_MISMATCH")

    async def test_ambiguous_missing_or_unavailable_inbounds_no_post(self):
        for result in (HttpResult(200, {"vless":[{"tag":"a"}],"vmess":[{"tag":"a"}]}),
                       HttpResult(200, {"vless":[{"tag":"b"}]}), HttpResult(401)):
            t=FakeTransport(result)
            p=MarzbanRetailPort("mb:test", t)
            self.assertFalse(await p.create("retail_test",data_limit_bytes=1024,expire=0,
                selected_inbound_tags=["a"],reset_strategy="no_reset",status="active",note=""))
            self.assertEqual(len(t.calls),1)

    async def test_modify_only_absolute_allowed_fields(self):
        t=FakeTransport(HttpResult(200,{"username":"retail_test"}), HttpResult(401))
        p=MarzbanRetailPort("mb:test",t)
        self.assertTrue(await p.modify("retail_test",expire=1800000000))
        self.assertFalse(await p.modify("retail_test",data_limit=200))
        for changes in ({"status":"active"},{"data_limit":0},{"expire":True},{"expire":1,"data_limit":1}):
            with self.assertRaises(ValueError):
                await p.modify("retail_test",**changes)
        self.assertEqual(t.calls,[("PUT","/api/user/retail_test",{"expire":1800000000}),
                                  ("PUT","/api/user/retail_test",{"data_limit":200})])

    async def test_invalid_identity_no_io(self):
        t=FakeTransport()
        p=MarzbanRetailPort("mb:test",t)
        with self.assertRaises(ValueError):
            await p.read("../admin/token")
        with self.assertRaises(ValueError):
            await p.create("retail_test",data_limit_bytes=0,expire=0,
                selected_inbound_tags=["a"],reset_strategy="no_reset",status="active",note="")
        self.assertEqual(t.calls,[])


class TransportTests(unittest.IsolatedAsyncioTestCase):
    def make_transport(self, replies):
        calls=[]
        options={}
        async def handler(req):
            calls.append(req)
            return replies.pop(0)
        def factory(**kwargs):
            options.update(kwargs)
            # Close the unused concrete transport to avoid resource leaks.
            # The real implementation selects retries=0; MockTransport only
            # replaces it for the hermetic HTTP protocol tests.
            concrete=kwargs.pop("transport")
            class MockClient(httpx.AsyncClient):
                async def __aexit__(self,*args):
                    await concrete.aclose()
                    return await super().__aexit__(*args)
            return MockClient(transport=httpx.MockTransport(handler), **kwargs)
        return HttpxMarzbanTransport("https://example.test/api","admin","fixture",
                                   client_factory=factory),calls,options

    async def test_auth_then_single_write_no_redirect_or_retry(self):
        for status in (401,307):
            t,calls,opts=self.make_transport([
                httpx.Response(200,json={"access_token":"fixture"}),
                httpx.Response(status,headers={"Location":"https://other.test"},json={"detail":"expired"}),
            ])
            r=await t.request("POST","/api/user",json_data={"username":"retail_test"})
            self.assertEqual(r.status,status)
            self.assertEqual(len(calls),2)
            self.assertEqual(str(calls[0].url),"https://example.test/api/admin/token")
            self.assertEqual(str(calls[1].url),"https://example.test/api/user")
            self.assertEqual(calls[1].headers["Authorization"],"Bearer fixture")
            self.assertIs(opts["follow_redirects"],False)
            self.assertIs(opts["trust_env"],False)

    async def test_auth_failure_is_not_user_404(self):
        for auth in (httpx.Response(404,json={"detail":"User not found"}),
                     httpx.Response(302,headers={"Location":"https://other.test"}),
                     httpx.Response(200,json={"access_token":"bad token"})):
            t,calls,_=self.make_transport([auth])
            r=await t.request("GET","/api/user/retail_test")
            self.assertIsNone(r.status)
            self.assertEqual(len(calls),1)

    async def test_oversize_or_non_json_never_absence(self):
        for body in (b"<html>not found</html>",b"x"*(2*1024**2+1)):
            t,calls,_=self.make_transport([httpx.Response(200,json={"access_token":"fixture"}),
                                         httpx.Response(404,content=body)])
            p=MarzbanRetailPort("mb:test",t)
            self.assertEqual((await p.read("retail_test")).kind,"UNKNOWN")
            self.assertEqual(len(calls),2)

    def test_https_and_no_url_credentials(self):
        for url in ("http://example.test","https://u:p@example.test","https://example.test?x=1",
                    "https://example.test/../api","https://example.test/%2e%2e"):
            with self.subTest(url=url),self.assertRaises(ValueError):
                HttpxMarzbanTransport(url,"admin","fixture")
