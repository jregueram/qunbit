"""Pinned Trading 212 USD equity identities. IEX provides prices and volume."""
EXPECTED={
  "AAPL": [
    "US0378331005",
    "Apple"
  ],
  "ABNB": [
    "US0090661010",
    "Airbnb"
  ],
  "AMD": [
    "US0079031078",
    "Advanced Micro Devices"
  ],
  "AVGO": [
    "US11135F1012",
    "Broadcom"
  ],
  "BABA": [
    "US01609W1027",
    "Alibaba"
  ],
  "BAC": [
    "US0605051046",
    "Bank of America"
  ],
  "C": [
    "US1729674242",
    "Citigroup"
  ],
  "CVX": [
    "US1667641005",
    "Chevron"
  ],
  "DIS": [
    "US2546871060",
    "Walt Disney"
  ],
  "F": [
    "US3453708600",
    "Ford Motor"
  ],
  "GOOGL": [
    "US02079K3059",
    "Alphabet (Class A)"
  ],
  "HOOD": [
    "US7707001027",
    "Robinhood Markets"
  ],
  "HSBC": [
    "US4042804066",
    "HSBC"
  ],
  "IBM": [
    "US4592001014",
    "IBM"
  ],
  "INTC": [
    "US4581401001",
    "Intel"
  ],
  "ITUB": [
    "US4655621062",
    "Itau Unibanco Holding"
  ],
  "KO": [
    "US1912161007",
    "Coca-Cola"
  ],
  "MU": [
    "US5951121038",
    "Micron Technology"
  ],
  "NFLX": [
    "US64110L1061",
    "Netflix"
  ],
  "NIO": [
    "US62914V1061",
    "NIO"
  ],
  "NKE": [
    "US6541061031",
    "Nike"
  ],
  "NU": [
    "KYG6683N1034",
    "NU Holdings"
  ],
  "NVO": [
    "US6701002056",
    "Novo Nordisk"
  ],
  "ORCL": [
    "US68389X1054",
    "Oracle"
  ],
  "PFE": [
    "US7170811035",
    "Pfizer"
  ],
  "PLTR": [
    "US69608A1088",
    "Palantir"
  ],
  "PYPL": [
    "US70450Y1038",
    "PayPal"
  ],
  "QCOM": [
    "US7475251036",
    "Qualcomm"
  ],
  "RIO": [
    "US7672041008",
    "Rio Tinto"
  ],
  "SAP": [
    "US8030542042",
    "SAP"
  ],
  "SHEL": [
    "US7802593050",
    "Shell"
  ],
  "SHOP": [
    "CA82509L1076",
    "Shopify"
  ],
  "SNY": [
    "US80105N1054",
    "Sanofi"
  ],
  "T": [
    "US00206R1023",
    "AT&T"
  ],
  "TM": [
    "US8923313071",
    "Toyota Motor"
  ],
  "TSLA": [
    "US88160R1014",
    "Tesla"
  ],
  "TSM": [
    "US8740391003",
    "Taiwan Semiconductor Manufacturing"
  ],
  "UBER": [
    "US90353T1007",
    "Uber Technologies"
  ],
  "VALE": [
    "US91912E1055",
    "Vale"
  ],
  "WMT": [
    "US9311421039",
    "Walmart"
  ],
  "XOM": [
    "US30233Q1085",
    "ExxonMobil"
  ]
}

def matched(rows):
    return {r['ticker'][:-6]:r['isin'] for r in rows
            if r.get("type")=="STOCK" and r.get("currencyCode")=="USD"
            and r.get("ticker","").endswith("_US_EQ") and r["ticker"][:-6] in EXPECTED
            and r.get("isin")==EXPECTED[r["ticker"][:-6]][0]}


def catalog(directory,now):
    import json
    try:
        x=json.loads((directory/"paper-trading212-112.json").read_bytes())
        if x.get("authenticated") is True and 0<=now-x["checked"]<300 and 0<=now-x["catalog_at"]<3900:
            return {k:v for k,v in x["iex_matches"].items() if k in EXPECTED and EXPECTED[k][0]==v}
    except (OSError,ValueError,TypeError,KeyError,AttributeError):pass
    return {}
