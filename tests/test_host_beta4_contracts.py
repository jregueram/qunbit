"""Independent loopback checks for the HP bridge and role boundaries of the paper server."""
from contextlib import ExitStack
from pathlib import Path
import ipaddress
import socket
import ssl
import tempfile
import threading
import unittest
from unittest.mock import patch

from scripts import lan_bridge


class HostTransport(unittest.TestCase):
    def test_trust_hostname_and_minimum_version_using_actual_bridge(self):
        with ExitStack() as stack:
            temp=Path(stack.enter_context(tempfile.TemporaryDirectory()))
            stack.enter_context(patch.object(lan_bridge,"PROFILE_DIR",temp))
            stack.enter_context(patch.object(lan_bridge,"BIND","127.0.0.1",create=True))
            lan_bridge.provision()
            bridge=stack.enter_context(lan_bridge.server(check=True))
            self.assertTrue(ipaddress.ip_address(bridge.server_address[0]).is_loopback)
            self.assertGreaterEqual(bridge.tls.minimum_version,ssl.TLSVersion.TLSv1_2)
            thread=threading.Thread(target=bridge.serve_forever,daemon=True)
            thread.start()
            stack.callback(thread.join)
            stack.callback(bridge.shutdown)
            trusted=ssl.create_default_context(cafile=str(temp/"ca.crt"))
            def connect(context,hostname):
                with socket.create_connection(bridge.server_address,timeout=4) as tcp:
                    with context.wrap_socket(tcp,server_hostname=hostname) as secure:
                        return secure.version()
            self.assertIn(connect(trusted,"127.0.0.1"),{"TLSv1.2","TLSv1.3"})
            empty=ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            with self.assertRaises(ssl.SSLCertVerificationError):
                connect(empty,"127.0.0.1")
            with self.assertRaises(ssl.SSLCertVerificationError):
                connect(trusted,"wrong.invalid")


class RoleMatrix(unittest.TestCase):
    def test_guest_member_owner_private_routes(self):
        from tests.test_community import Investors
        setup=Investors()
        self.addCleanup(setup.doCleanups)
        setup.setUp()
        guest=setup.client()
        owner=setup.client()
        self.assertEqual(setup.post(owner,"login",setup.owner_creds).status_code,200)
        # Compare actual application responses in isolated profile and never access
        # the HP's live identity, ledger or remote origin.
        for role,client,is_owner,is_member in (("guest",guest,False,False),("member",setup.first,False,True),
                                                ("owner",owner,True,False)):
            for route,permitted in (("me",is_owner),("orders",is_owner),("learning/evidence",is_owner),
                                    ("community/me",is_member)):
                with self.subTest(role=role,route=route):
                    self.assertEqual(setup.get(client,route).status_code,200 if permitted else 401)
            with self.subTest(role=role,action="halt"):
                self.assertEqual(setup.post(client,"control",{"action":"halt"}).status_code,200 if is_owner else 401)
