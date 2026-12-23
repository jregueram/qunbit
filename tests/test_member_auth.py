"""Account mail links are isolated from the owner and are one-use."""
from contextlib import closing
from dataclasses import replace
from pathlib import Path
import secrets
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from werkzeug.test import Client
from werkzeug.wrappers import Response
from agents.registry import Registry
from backend.identity import Accounts,Settings
from backend.server import Application
from paper_trading.v2_engine import Engine

class MemberAuth(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root=Path(temp.name)
        self.origin="http://127.0.0.1:8765"
        settings=Settings(self.origin,smtp_host="smtp.example.invalid",smtp_sender="sender@example.invalid")
        self.owner_password=secrets.token_urlsafe(20)
        self.member_password=secrets.token_urlsafe(20)
        self.other_password=secrets.token_urlsafe(20)
        accounts=Accounts(self.root/"identity.sqlite3",settings)
        accounts.email_register("owner@example.invalid",self.owner_password)
        roles=Registry(self.root/"agents.sqlite3")
        self.app=Application(settings,accounts,Engine(self.root,roles),roles)
        self.owner,self.member,self.other,self.guest=[Client(self.app,Response) for _ in range(4)]
        self.assertEqual(self.post(self.owner,"login",{"email":"owner@example.invalid","password":self.owner_password}).status_code,200)
        for client,email,password in ((self.member,"member@example.invalid",self.member_password),(self.other,"other@example.invalid",self.other_password)):
            self.assertEqual(self.post(client,"community/register",{"email":email,"password":password}).status_code,200)
    def post(self,client,path,body):
        return client.post("/api/"+path,base_url=self.origin,headers={"Origin":self.origin},json=body)
    def get(self,client,path):
        return client.get("/api/"+path,base_url=self.origin)
    def test_verification_is_one_use_and_not_an_owner_session(self):
        path="community/email/"
        self.assertEqual(self.get(self.guest,path+"status").status_code,401)
        self.assertEqual(self.get(self.owner,path+"status").status_code,401)
        initial=self.get(self.member,path+"status").json
        self.assertEqual(initial,{"role":"member","verified":False,"email_delivery_available":True})
        with patch("backend.member_auth.send_link") as mail:
            self.assertEqual(self.post(self.member,path+"request",{}).status_code,200)
            self.assertEqual(self.post(self.member,path+"request",{}).status_code,200)
            mail.assert_called_once()
            _,email,purpose,token=mail.call_args.args
            self.assertEqual((email,purpose),("member@example.invalid","verify"))
        with closing(sqlite3.connect(self.root/"community.sqlite3")) as db:
            self.assertNotIn(token," ".join(str(row) for row in db.execute("SELECT * FROM member_email_tokens")))
        self.assertEqual(self.post(self.guest,path+"verify",{"token":token}).status_code,200)
        self.assertEqual(self.post(self.guest,path+"verify",{"token":token}).status_code,403)
        self.assertTrue(self.get(self.member,path+"status").json["verified"])
        self.assertFalse(self.get(self.other,path+"status").json["verified"])
        self.assertEqual(self.get(self.guest,"state").status_code,401)
        self.assertEqual(self.get(self.member,"state").status_code,401)
    def test_reset_revokes_only_target_member_sessions_and_preserves_wallet(self):
        path="community/password/"
        wallet=self.get(self.member,"community/me").json
        with patch("backend.member_auth.send_link") as mail:
            known=self.post(self.guest,path+"request",{"email":"member@example.invalid"})
            unknown=self.post(self.guest,path+"request",{"email":"unknown@example.invalid"})
            self.assertEqual((known.status_code,known.json),(unknown.status_code,unknown.json))
            mail.assert_called_once()
            token=mail.call_args.args[-1]
        new_password=secrets.token_urlsafe(24)
        self.assertEqual(self.post(self.guest,path+"reset",{"token":token,"password":"short"}).status_code,400)
        self.assertEqual(self.post(self.guest,path+"reset",{"token":token,"password":new_password}).status_code,200)
        self.assertEqual(self.post(self.guest,path+"reset",{"token":token,"password":new_password}).status_code,403)
        self.assertEqual(self.get(self.member,"community/me").status_code,401)
        self.assertEqual(self.get(self.other,"community/me").status_code,200)
        self.assertEqual(self.get(self.owner,"state").status_code,200)
        self.assertEqual(self.post(self.member,"community/login",{"email":"member@example.invalid","password":self.member_password}).status_code,401)
        self.assertEqual(self.post(self.member,"community/login",{"email":"member@example.invalid","password":new_password}).status_code,200)
        self.assertEqual(self.get(self.member,"community/me").json,wallet)
        self.assertTrue(self.get(self.member,"community/email/status").json["verified"])
    def test_expiry_and_missing_mail_service_are_explicit(self):
        with patch("backend.member_auth.send_link") as mail:
            self.assertEqual(self.post(self.member,"community/email/request",{}).status_code,200)
            token=mail.call_args.args[-1]
        prior=self.app.community.clock()
        self.app.community.clock=lambda:prior+901
        self.assertEqual(self.post(self.guest,"community/email/verify",{"token":token}).status_code,403)
        self.app.settings=replace(self.app.settings,smtp_host="",smtp_sender="")
        status=self.get(self.member,"community/email/status").json
        self.assertFalse(status["verified"])
        self.assertFalse(status["email_delivery_available"])
        self.assertEqual(self.post(self.member,"community/email/request",{}).status_code,503)
        self.assertEqual(self.post(self.guest,"community/password/request",{"email":"member@example.invalid"}).status_code,503)
