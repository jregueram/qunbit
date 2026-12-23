"""Local, interactive Alpaca Paper enrollment.

Run from the owner's Windows terminal. Credentials are never command-line
arguments, are not printed, and are validated only against fixed paper/data
GET endpoints before saving with the existing Windows CurrentUser DPAPI.
"""
import getpass,json,os,re,subprocess,sys,warnings
from pathlib import Path
from urllib.error import HTTPError

ROOT=Path(__file__).resolve().parents[1]
def configure(directory,key,secret,*,read=None):
    if read is None:
        from backend.cross_assets import _read
        read=_read
    from backend.personal_finance import seal,unseal
    if not re.fullmatch(r"[A-Za-z0-9_-]{10,100}",key) or not re.fullmatch(r"[A-Za-z0-9_+/=-]{15,200}",secret):
        raise ValueError("invalid credential format")
    directory=Path(directory)
    dest=directory/"alpaca-paper.vault"
    tmp=directory/"alpaca-paper-new.vault"
    if dest.exists() or tmp.exists():raise FileExistsError("existing credentials are not overwritten")
    h={"APCA-API-KEY-ID":key,"APCA-API-SECRET-KEY":secret}
    account,_=read("https://paper-api.alpaca.markets/v2/account",h)
    if account.get("status")!="ACTIVE" or account.get("currency")!="USD":
        raise ValueError("paper account not active")
    if account.get("account_blocked") is not False or account.get("trading_blocked") is not False:
        raise ValueError("paper account restricted")
    clock,_=read("https://paper-api.alpaca.markets/v2/clock",h)
    quotes,_=read("https://data.alpaca.markets/v2/stocks/quotes/latest?symbols=AAPL,MSFT,SPY,VOO&feed=iex",h)
    if not isinstance(quotes.get("quotes"),dict):raise ValueError("IEX schema")
    body={"kind":"alpaca-paper-v1","key":key,"secret":secret}
    blob=seal(body)
    if unseal(blob)!=body:raise RuntimeError("DPAPI verification")
    # Only the caller that created the exclusive temporary file may remove it.
    pending = tmp.open("xb")
    try:
        with pending:
            pending.write(blob)
            pending.flush()
            os.fsync(pending.fileno())
        user = subprocess.check_output(["whoami.exe"], text=True).strip()
        subprocess.run(["icacls.exe", str(tmp), "/inheritance:r", "/grant:r",
                        user + ":(F)", "*S-1-5-18:(F)"], check=True, capture_output=True)
        # Windows rename will not overwrite an existing destination.
        tmp.rename(dest)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return dict(paper_authenticated=True,market_open=clock.get("is_open"),iex_symbols=len(quotes["quotes"]),vault_encrypted=True)

def main():
    if os.name!="nt" or not sys.stdin.isatty():
        print("Ejecuta este asistente directamente en la terminal local del HP.")
        return 2
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error",getpass.GetPassWarning)
            key=getpass.getpass("Alpaca Paper API Key ID (oculta): ").strip()
            secret=getpass.getpass("Alpaca Paper Secret Key (oculta): ").strip()
        print(json.dumps(configure(ROOT/"data/qunbit-v02",key,secret)),flush=True)
        return 0
    except HTTPError as e:print("Alpaca devolvio HTTP",e.code)
    except FileExistsError:print("Ya hay un fichero de credenciales; no se ha sobrescrito.")
    except (Exception,KeyboardInterrupt) as e:print("Configuracion no completada:",type(e).__name__)
    return 1
if __name__=="__main__":sys.exit(main())
