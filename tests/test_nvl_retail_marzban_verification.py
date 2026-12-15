from dataclasses import replace
import unittest
import uuid

from nvl_retail_core_contract import OperationRequest
import nvl_retail_marzban_verification as m


def create_request(**changes):
    values = dict(operation_id=str(uuid.uuid4()), order_id=str(uuid.uuid4()),
                  customer_id=7, product_version_id=3, service_type="v2ray",
                  action="create", duration_days=30, users_limit=2)
    values.update(changes)
    return OperationRequest(**values)


def prepare(req=None, **changes):
    args = dict(reserved_username="retail_test", anchor_epoch=1800000000,
                inbound_tags=["vless-a", "vmess-b"])
    args.update(changes)
    return m.prepare_create(req or create_request(), **args)


def payload(intent):
    return dict(username=intent.username, expire=intent.expire,
                data_limit=intent.quota_bytes, note=intent.note, status="active",
                data_limit_reset_strategy="no_reset",
                inbounds={"vless":["vless-a"],"vmess":["vmess-b"]},
                subscription_url="/sub/fixture")


def change_request(**changes):
    values = dict(operation_id=str(uuid.uuid4()), order_id=str(uuid.uuid4()),
                  customer_id=7, product_version_id=3, service_type="v2ray",
                  action="renew", service_ref="core:fixture", value_kind="expiry_epoch",
                  expected_value=1800000000, target_value=1800001000)
    values.update(changes)
    return OperationRequest(**values)


class VerificationTests(unittest.TestCase):
    def test_validity_boundaries(self):
        now=1800000000
        expiry=m.extend_expiry(0,now,30)
        self.assertEqual(expiry,now+30*86400)
        self.assertEqual(m.remaining_days(expiry,now+1),30)
        self.assertEqual(m.remaining_days(expiry,now+86400),29)
        self.assertEqual(m.remaining_days(expiry,expiry-1),1)
        self.assertEqual(m.remaining_days(expiry,expiry),0)
        self.assertEqual(m.remaining_days(expiry,expiry+1),0)
        self.assertIsNone(m.remaining_days(0,now))
        self.assertEqual(m.extend_expiry(expiry,now,20),expiry+20*86400)
        self.assertEqual(m.extend_expiry(now-1,now,20),now+20*86400)
        with self.assertRaises(ValueError):
            m.extend_expiry(0,now,0)
        with self.assertRaises(ValueError):
            m.remaining_days(True,now)

    def test_create_absolute_and_existing_note_format(self):
        x = prepare()
        self.assertEqual(x.expire, 1800000000 + 30 * 86400)
        self.assertEqual(x.kwargs(), dict(data_limit_bytes=0, expire=x.expire,
            selected_inbound_tags=["vless-a","vmess-b"], reset_strategy="no_reset",
            status="active", note="IP_LIMIT:2"))
        self.assertEqual(x.kwargs(), x.kwargs())
        self.assertEqual(m.inspect_create(x, payload(x)), "FIELD_MATCH")

    def test_volume_without_expiry_and_limit(self):
        req = create_request(service_type="v2ray_vol", duration_days=0,
                             users_limit=None, quota_bytes=10*1024**3)
        x = prepare(req)
        self.assertEqual((x.expire, x.quota_bytes, x.note), (0,10*1024**3,""))
        self.assertEqual(m.inspect_create(x, payload(x)), "FIELD_MATCH")
        with self.assertRaises(ValueError):
            prepare(replace(req, quota_bytes=101*1024**4))

    def test_invalid_create_fails_closed(self):
        for args in (dict(inbound_tags=[]), dict(inbound_tags=["x","x"]),
                     dict(inbound_tags=["x\n"]), dict(anchor_epoch=True),
                     dict(reserved_username="https://invalid")):
            with self.subTest(args=args), self.assertRaises(ValueError):
                prepare(**args)
        with self.assertRaises(ValueError):
            prepare(create_request(service_type="ssh"))

    def test_remote_fields_and_missing_data(self):
        x = prepare()
        for change in (dict(username="other"), dict(data_limit=1),
                       dict(expire=x.expire+1), dict(note=""),
                       dict(status="disabled"), dict(inbounds={"vless":["other"]}),
                       dict(data_limit_reset_strategy="day")):
            self.assertEqual(m.inspect_create(x, {**payload(x),**change}), "MISMATCH")
        for field in ("expire","data_limit","inbounds","subscription_url"):
            p=payload(x)
            del p[field]
            self.assertEqual(m.inspect_create(x,p), "UNKNOWN")
        self.assertEqual(m.inspect_create(x, {**payload(x),"data_limit":False}), "UNKNOWN")
        self.assertEqual(m.inspect_create(x, {**payload(x),"data_limit":None}), "FIELD_MATCH")

    def test_absolute_renewal_and_conflict(self):
        x = m.prepare_change(change_request(), owned_username="retail_test")
        p = dict(username=x.username, data_limit=0, status="expired", expire=x.expected)
        self.assertEqual(x.kwargs(), {"expire":x.target})
        self.assertEqual(m.inspect_change(x,p),"EXPECTED_MATCH")
        self.assertEqual(m.inspect_change(x,{**p,"expire":x.target}),"TARGET_MATCH")
        self.assertEqual(m.inspect_change(x,{**p,"expire":x.target+1}),"MISMATCH")
        self.assertEqual(m.inspect_change(x,{**p,"status":"disabled"}),"MISMATCH")
        self.assertEqual(m.inspect_change(x,{**p,"data_limit":1}),"MISMATCH")

    def test_absolute_volume_does_not_reset_usage(self):
        r=change_request(service_type="v2ray_vol",action="add_volume",
                         value_kind="quota_bytes",expected_value=100,target_value=200)
        x=m.prepare_change(r,owned_username="retail_test")
        self.assertEqual(x.kwargs(),{"data_limit":200})
        p=dict(username=x.username,data_limit=100,status="limited",
               data_limit_reset_strategy="no_reset")
        self.assertEqual(m.inspect_change(x,p),"EXPECTED_MATCH")
        self.assertEqual(m.inspect_change(x,{**p,"data_limit":200}),"TARGET_MATCH")
        self.assertEqual(m.inspect_change(x,{**p,"data_limit_reset_strategy":"day"}),"MISMATCH")
        with self.assertRaises(ValueError):
            m.prepare_change(replace(r,target_value=101*1024**4),owned_username="retail_test")


class BackendTests(unittest.IsolatedAsyncioTestCase):
    async def test_get_only_and_no_error_payload_leak(self):
        x=prepare()
        class Fake:
            def __init__(self,result): self.result=result; self.calls=[]
            async def get_user(self,username):
                self.calls.append(username)
                if isinstance(self.result,Exception): raise self.result
                return self.result
        for result,expected in (((True,payload(x)),"FIELD_MATCH"),
                                 ((False,{"detail":"not found"}),"UNKNOWN"),
                                 ((False,"secret backend error"),"UNKNOWN"),
                                 (TimeoutError("secret"),"UNKNOWN")):
            f=Fake(result)
            self.assertEqual(await m.inspect_backend(f,x),expected)
            self.assertEqual(f.calls,[x.username])


class ProtocolVerificationTests(unittest.TestCase):
    def test_exact_proxy_and_inbound_group_match(self):
        from nvl_retail_marzban_verification import protocols_match
        payload={"inbounds":{"vless":["a"],"vmess":["b"]},"proxies":{"vless":{},"vmess":{}}}
        self.assertTrue(protocols_match(payload,{"vless":["a"],"vmess":["b"]}))
        self.assertFalse(protocols_match(payload,{"vmess":["a"],"vless":["b"]}))
        self.assertFalse(protocols_match(dict(payload,proxies={"vless":{}})))
        self.assertFalse(protocols_match(dict(payload,proxies={"vless":{},"vmess":{},"trojan":{}})))
