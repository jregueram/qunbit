"""Verify selected OHLCVT members of Kraken's immutable multipart ZIP using HTTP ranges."""

from bisect import bisect_right
from concurrent.futures import ThreadPoolExecutor
import csv
from datetime import UTC, datetime
from decimal import Decimal
import gzip
import hashlib
import io
import json
from pathlib import Path
import re
import time
from urllib.request import Request, urlopen
import zipfile

from market_replay.cost_guard_study import canonical, PRODUCTS, INTERVAL

ROOT = Path(__file__).resolve().parents[1]
ARCHIVE = ROOT/"docs/ENTRY_FEE_QUARTERS_INPUT.json.gz"
SUPPORT = "https://support.kraken.com/articles/360047124832-downloadable-historical-ohlcvt-open-high-low-close-volume-trades-data"
BASE = "https://assets.kraken.com/marketing/institutions/Kraken_OHLCVT_Full.zip.part"
STARTS = tuple(int(datetime.fromisoformat(d+"T00:00:00+00:00").timestamp())
               for d in ("2025-10-13","2026-01-12","2026-04-13","2026-07-13"))
WARM = 32
WEEK = 7*86400
NAMES={"BTC":{"XBTUSD","BTCUSD"},"ETH":{"ETHUSD"},"SOL":{"SOLUSD"},"XRP":{"XRPUSD"},
       "DOGE":{"XDGUSD","DOGEUSD"},"ADA":{"ADAUSD"}}


def fetch_range(url, start, end, etag=None):
    headers={"Range":f"bytes={start}-{end}","User-Agent":"Qunbit public historical CSV study",
             "Accept-Encoding":"identity"}
    if etag:
        headers["If-Match"]=etag
    with urlopen(Request(url,headers=headers),timeout=30) as reply:
        match=re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)",reply.headers.get("Content-Range",""))
        tag=reply.headers.get("ETag")
        if (reply.status!=206 or not match or (int(match[1]),int(match[2]))!=(start,end)
                or not tag or etag and tag!=etag):
            raise ValueError("Incomplete or changed Kraken data range")
        body=reply.read(end-start+2)
        if len(body)!=end-start+1:
            raise ValueError("Truncated Kraken ZIP range")
        return body,int(match[3]),tag


class RemoteArchive(io.RawIOBase):
    def __init__(self):
        urls=[BASE+f"{i:02}" for i in range(5)]
        with ThreadPoolExecutor(5) as pool:
            headers=list(pool.map(lambda u:fetch_range(u,0,0),urls))
        total=0
        self.parts=[]
        self.starts=[]
        for u,(_,size,tag) in zip(urls,headers):
            self.starts.append(total)
            self.parts.append(dict(url=u,size=size,etag=tag))
            total+=size
        self.size=total
        self.pos=0
        self.cached=(0,b"")

    def seekable(self):
        return True

    def tell(self):
        return self.pos

    def seek(self,offset,whence=0):
        self.pos=(0,self.pos,self.size)[whence]+offset
        if self.pos<0:
            raise OSError("Negative seek")
        return self.pos

    def read(self,n=-1):
        n=min(self.size-self.pos,n if n>=0 else self.size-self.pos)
        if n<=0:
            return b""
        origin,data=self.cached
        if not (origin<=self.pos and self.pos+n<=origin+len(data)):
            origin=self.pos
            wanted=min(self.size-origin,max(n,1024*1024))
            pieces=[]
            while wanted:
                cursor=origin+sum(len(p) for p in pieces)
                i=bisect_right(self.starts,cursor)-1
                p=self.parts[i]
                start=cursor-self.starts[i]
                length=min(wanted,p["size"]-start)
                piece,size,_=fetch_range(p["url"],start,start+length-1,p["etag"])
                if size!=p["size"]:
                    raise ValueError("Multipart size changed")
                pieces.append(piece)
                wanted-=length
            data=b"".join(pieces)
            self.cached=(origin,data)
        offset=self.pos-origin
        self.pos+=n
        return data[offset:offset+n]


def capture():
    remote=RemoteArchive()
    windows={str(t):{} for t in STARTS}
    members={}
    with zipfile.ZipFile(remote) as archive:
        for asset in PRODUCTS:
            accepted={k+"_5.csv" for k in NAMES[asset]}
            matches=[m for m in archive.infolist() if Path(m.filename).name in accepted and "__MACOSX" not in m.filename]
            if len(matches)!=1:
                raise ValueError(f"{asset} missing/ambiguous public archive member: {len(matches)}")
            info=matches[0]
            # Reading to EOF verifies the ZIP member's CRC. The digest additionally binds the CSV.
            raw=archive.read(info)
            members[asset]=dict(name=info.filename,crc32=f"{info.CRC:08x}",bytes=info.file_size,
                                sha256=hashlib.sha256(raw).hexdigest())
            dated={t:[] for t in STARTS}
            anchors={}
            previous=None
            with io.TextIOWrapper(io.BytesIO(raw),encoding="utf-8-sig",newline="") as file:
                for line in csv.reader(file):
                    if line and line[0].lower() in ("time","timestamp"):
                        continue
                    if len(line)!=7:
                        raise ValueError(f"Unexpected Kraken OHLCVT row in {info.filename}")
                    ts=int(line[0])
                    if ts%INTERVAL or previous is not None and ts<=previous:
                        raise ValueError("Invalid archive chronology")
                    previous=ts
                    for t in STARTS:
                        if ts<t-WARM*INTERVAL:
                            anchors[t]=[ts,line[4]]
                        elif ts<t+WEEK:
                            o,h,l,c,v=map(Decimal,line[1:6])
                            trades=int(line[6])
                            if not 0<l<=min(o,c)<=max(o,c)<=h or v<=0 or trades<=0:
                                raise ValueError("Invalid traded Kraken candle")
                            dated[t].append([ts,*line[1:6],trades])
            for t,rows in dated.items():
                if t not in anchors or not rows or previous<t+WEEK:
                    raise ValueError(f"Uncovered instrument {asset}, {t}")
                windows[str(t)][asset]={"previous":anchors[t],"traded":rows}
    return {"source":SUPPORT,"captured":datetime.fromtimestamp(time.time(),UTC).isoformat(),
            "parts":remote.parts,"members":members,"windows":windows}


if __name__=="__main__":
    if ARCHIVE.exists():
        raise SystemExit("Frozen input already exists")
    data=capture()
    with ARCHIVE.open("xb") as file:
        file.write(gzip.compress(canonical(data),mtime=0))
    print(ARCHIVE.name,ARCHIVE.stat().st_size)
