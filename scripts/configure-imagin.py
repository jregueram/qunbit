"""Prepare the local DPAPI-protected Enable Banking AIS identity on the HP."""
import argparse
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from backend.imagin_ais import config_path
from backend.personal_finance import seal, unseal
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--application-id")
    parser.add_argument("--redirect-uri")
    parser.add_argument("--confirm-free-own-accounts",action="store_true")
    args=parser.parse_args()
    cfg=config_path()
    folder=cfg.parent
    folder.mkdir(parents=True,exist_ok=True)
    identity=folder/"enablebanking-identity.dpapi"
    cert_path=folder/"enablebanking-public.crt"
    if not identity.exists():
        key=rsa.generate_private_key(public_exponent=65537,key_size=3072)
        subject=x509.Name([x509.NameAttribute(NameOID.COMMON_NAME,"Qunbit Personal AIS")])
        now=datetime.now(timezone.utc)
        cert=x509.CertificateBuilder().subject_name(subject).issuer_name(subject).public_key(key.public_key()).serial_number(
            x509.random_serial_number()).not_valid_before(now-timedelta(minutes=1)).not_valid_after(now+timedelta(days=365)).sign(key,hashes.SHA256())
        private=key.private_bytes(serialization.Encoding.PEM,serialization.PrivateFormat.PKCS8,serialization.NoEncryption()).decode()
        with identity.open("xb") as file:
            file.write(seal(dict(private_key=private,public=cert.public_bytes(serialization.Encoding.PEM).decode())))
    material=unseal(identity.read_bytes())
    cert_path.write_text(material["public"],encoding="ascii")
    print("Certificado público para registrar:",cert_path)
    if not args.application_id: return
    url=urlsplit(args.redirect_uri or "")
    if url.scheme!="https" or not url.hostname or url.username or url.password or url.path!="/index.html" or url.query or url.fragment:
        parser.error("Se requiere la URL HTTPS pública de Qunbit terminada en /index.html.")
    if not args.confirm_free_own_accounts: parser.error("Verifica primero las condiciones gratuitas de la aplicación restringida a cuentas propias.")
    config=dict(app_id=str(uuid.UUID(args.application_id)),redirect_uri=args.redirect_uri,
                restricted_free_confirmed=True,private_key=material["private_key"])
    target=cfg.with_suffix(".tmp")
    target.write_bytes(seal(config))
    os.replace(target,cfg)
    print("Identidad AIS configurada en el HP.")

if __name__=="__main__":
    main()
