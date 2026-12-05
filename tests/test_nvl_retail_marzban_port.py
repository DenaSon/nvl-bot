import unittest

from nvl_retail_marzban_port import (
    AiohttpMarzbanTransport, HttpResult, MarzbanRetailPort,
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
                          HttpResult(201, {"username":"retail_test"}))
        p = MarzbanRetailPort("mb:test", t)
        self.assertTrue(await p.create("retail_test", data_limit_bytes=0, expire=1800000000,
            selected_inbound_tags=["a"], reset_strategy="no_reset",status="active",note="IP_LIMIT:2"))
        self.assertEqual(t.calls, [
            ("GET","/api/inbounds",None),
            ("POST","/api/user",dict(username="retail_test",proxies={"vless":{}},
                inbounds={"vless":["a"]},data_limit=0,expire=1800000000,status="active",
                data_limit_reset_strategy="no_reset",note="IP_LIMIT:2"))
        ])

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


class Body:
    def __init__(self, data):
        self.data=data
    async def iter_chunked(self, size):
        yield self.data


class Response:
    def __init__(self,status,body):
        self.status=status
        self.content=Body(body)
    async def __aenter__(self):
        return self
    async def __aexit__(self,*args):
        return False


class Session:
    def __init__(self,auth,response):
        self.auth=auth
        self.response=response
        self.calls=[]
    async def __aenter__(self):
        return self
    async def __aexit__(self,*args):
        return False
    def post(self,url,**kwargs):
        self.calls.append(("AUTH",url,kwargs))
        return self.auth
    def request(self,method,url,**kwargs):
        self.calls.append((method,url,kwargs))
        return self.response


class TransportTests(unittest.IsolatedAsyncioTestCase):
    async def test_auth_then_single_write_no_redirect_or_retry(self):
        s=Session(Response(200,b'{"access_token":"fixture"}'),Response(401,b'{"detail":"expired"}'))
        opts={}
        def factory(**kwargs):
            opts.update(kwargs)
            return s
        t=AiohttpMarzbanTransport("https://example.test/api","admin","fixture",session_factory=factory)
        r=await t.request("POST","/api/user",json_data={"username":"retail_test"})
        self.assertEqual(r.status,401)
        self.assertEqual(len(s.calls),2)
        self.assertEqual(s.calls[0][1],"https://example.test/api/admin/token")
        self.assertEqual(s.calls[1][1],"https://example.test/api/user")
        self.assertEqual(s.calls[1][2]["headers"]["Authorization"],"Bearer fixture")
        self.assertTrue(all(c[2]["allow_redirects"] is False for c in s.calls))
        self.assertIs(opts["trust_env"],False)

    async def test_auth_failure_is_not_user_404(self):
        for auth in (Response(404,b'{"detail":"User not found"}'),
                     Response(302,b''), Response(200,b'{"access_token":"bad token"}')):
            s=Session(auth,Response(404,b'{"detail":"User not found"}'))
            t=AiohttpMarzbanTransport("https://example.test","admin","fixture",session_factory=lambda **_:s)
            r=await t.request("GET","/api/user/retail_test")
            self.assertIsNone(r.status)
            self.assertEqual(len(s.calls),1)

    async def test_oversize_or_non_json_never_absence(self):
        for body in (b"<html>not found</html>",b"x"*(2*1024**2+1)):
            s=Session(Response(200,b'{"access_token":"fixture"}'),Response(404,body))
            t=AiohttpMarzbanTransport("https://example.test","admin","fixture",session_factory=lambda **_:s)
            p=MarzbanRetailPort("mb:test",t)
            self.assertEqual((await p.read("retail_test")).kind,"UNKNOWN")

    def test_https_and_no_url_credentials(self):
        for url in ("http://example.test","https://u:p@example.test","https://example.test?x=1",
                    "https://example.test/../api","https://example.test/%2e%2e"):
            with self.subTest(url=url),self.assertRaises(ValueError):
                AiohttpMarzbanTransport(url,"admin","fixture")
