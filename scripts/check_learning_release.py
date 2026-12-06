"""Verify the deployed HP release without changing the paper account."""
import argparse
import getpass
import http.client
from http.cookies import SimpleCookie
import json


def verify(port, release, login=None):
    origin = f"http://127.0.0.1:{port}"
    cookie = None

    def request(method, path, body=None, expected=200):
        nonlocal cookie
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
        try:
            headers = {"Accept":"application/json","Origin":origin}
            if cookie:
                headers["Cookie"] = cookie
            if body is not None:
                headers["Content-Type"]="application/json"
            conn.request(method, path, json.dumps(body) if body is not None else None, headers)
            reply=conn.getresponse()
            if reply.status != expected:
                raise RuntimeError(f"{path} HTTP {reply.status}, esperado {expected}")
            if path == "/api/login":
                session=SimpleCookie()
                for key,value in reply.getheaders():
                    if key.lower()=="set-cookie":
                        session.load(value)
                cookie="qunbit-session="+session["qunbit-session"].value
            return json.loads(reply.read(8_000_000))
        finally:
            conn.close()

    config=request("GET","/api/config")
    if (config.get("origin"),config.get("mode"),config.get("release_version")) != (origin,"paper",release):
        raise RuntimeError("La versión instalada, el origen o el modo paper no coinciden")
    request("GET","/api/learning/evidence", expected=401)
    result=dict(release=release,paper=True,anonymous_rejected=True,session_checked=False)
    if login:
        email,password=login()
        request("POST","/api/login",{"email":email,"password":password})
        try:
            evidence=request("GET","/api/learning/evidence")
            for key in ("ledger_status","discovery_status"):
                if evidence.get(key)!="readable":
                    raise RuntimeError(f"Diario sin lectura confirmada: {key}")
            if not isinstance(evidence.get("as_of"),(int,float)) or not all(k in evidence for k in
                ("training","public_signals","public_edits","recovery","quarantine","comparisons")):
                raise RuntimeError("Respuesta de aprendizaje incompleta")
            result["session_checked"]=True
        finally:
            request("POST","/api/logout",{})
    return result


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port",type=int,default=8765)
    parser.add_argument("--release",default="2.0.0-beta.22")
    parser.add_argument("--login",action="store_true",help="Verificar además la lectura con una sesión temporal")
    args=parser.parse_args()
    def prompt():
        return input("Correo de Qunbit: ").strip(), getpass.getpass("Contraseña de Qunbit: ")
    try:
        print(json.dumps(verify(args.port,args.release,prompt if args.login else None),indent=2))
    except (OSError,ValueError,RuntimeError,KeyError) as exc:
        parser.exit(1,f"Verificación incompleta: {exc}\n")
