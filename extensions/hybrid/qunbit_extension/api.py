"""Optional local authenticated analytical API. No real execution endpoints."""
from __future__ import annotations

import hmac
import os


def create_app(token: str | None = None, *, host_snapshot_reader=None):
    try:
        from fastapi import Depends, FastAPI, Header, HTTPException
        from pydantic import BaseModel, ConfigDict, Field
    except ImportError as exc:
        raise RuntimeError("Install qunbit-extension[api] to run the optional local API") from exc
    import pandas as pd
    from . import API_VERSION, __version__
    from .backtesting import json_safe
    from .integration import QunbitExtension
    from .providers import provider_status

    secret = token or os.environ.get("QUNBIT_EXTENSION_TOKEN", "")
    if len(secret) < 24:
        raise ValueError("Set QUNBIT_EXTENSION_TOKEN to a private random token of at least 24 characters")
    app = FastAPI(title="Qunbit Extension", version=__version__, docs_url=None, redoc_url=None, openapi_url=None)
    extension = QunbitExtension()

    def authenticated(authorization: str | None = Header(default=None)):
        actual = (authorization or "").removeprefix("Bearer ")
        if not hmac.compare_digest(actual, secret):
            raise HTTPException(status_code=401, detail="Authentication required")

    class AllocationRequest(BaseModel):
        model_config = ConfigDict(extra="forbid")
        returns: list[list[float]] = Field(min_length=10, max_length=2000)
        method: str = "mean_variance"

    class AnalysisRequest(BaseModel):
        model_config = ConfigDict(extra="forbid")
        rows: list[dict] = Field(min_length=2, max_length=2000)
        strategy: str = "trend"
        symbol: str = "ASSET"

    class QLSTMRequest(BaseModel):
        model_config = ConfigDict(extra="forbid")
        closes: list[float] = Field(min_length=8, max_length=96)
        timestamps: list[str] = Field(min_length=8, max_length=96)
        as_of: str
        epochs: int = Field(default=4, ge=1, le=8)

    class EuropeanQSPRequest(BaseModel):
        model_config = ConfigDict(extra="forbid")
        observed_at: str
        as_of: str
        expires_at: str
        spot: float = Field(gt=0)
        strike: float = Field(gt=0)
        volatility: float = Field(gt=0)
        rate: float
        dividend: float = 0.
        option: str = Field(default="call", pattern="^(call|put)$")
        steps: int = Field(default=32, ge=1, le=128)
        degree: int = Field(default=16, ge=1, le=64)
        shots: int = Field(default=4096, ge=1, le=1000000)
        seed: int = Field(default=0, ge=0, le=4294967295)

    class CompatibleRequest(BaseModel):
        model_config = ConfigDict(extra="forbid")
        timestamps: list[str] = Field(min_length=142, max_length=2000)
        symbols: list[str] = Field(min_length=2, max_length=12)
        prices: list[list[float]] = Field(min_length=142, max_length=2000)
        account: dict
        quantum_enabled: bool = True
        allocation_control: str = Field(default="algorithm", pattern="^(algorithm|legacy_reference)$")

    @app.get("/health")
    def health():
        return {"status": "ok", "api": API_VERSION, "mode": "PAPER_RESEARCH", "live_trading": False}

    @app.get("/v1/describe", dependencies=[Depends(authenticated)])
    def describe():
        return extension.describe()

    @app.get("/v1/providers", dependencies=[Depends(authenticated)])
    def providers():
        return provider_status(host_snapshot=host_snapshot_reader() if host_snapshot_reader else None)

    @app.get("/v1/capabilities", dependencies=[Depends(authenticated)])
    def capabilities():
        from .catalog import capabilities as read_capabilities
        return read_capabilities()

    @app.get("/v1/openapi.json", dependencies=[Depends(authenticated)])
    def schema():
        return app.openapi()

    # Assign concrete annotations because nested models plus postponed annotations
    # cannot be resolved from module globals by all FastAPI versions.
    def allocate(request):
        if any(len(row) > 30 for row in request.returns):
            raise HTTPException(422, "At most 30 assets per local API request")
        try:
            return extension.allocate(request.returns, method=request.method)
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(422, str(exc)) from exc
    allocate.__annotations__["request"] = AllocationRequest
    app.post("/v1/allocate", dependencies=[Depends(authenticated)])(allocate)

    def analyze(request):
        try:
            from .contracts import utc
            data = pd.DataFrame(request.rows)
            if "timestamp" not in data:
                raise ValueError("timestamp column required")
            data.index = pd.DatetimeIndex([utc(t) for t in data.pop("timestamp")])
            return extension.analyze(data, strategy=request.strategy, symbol=request.symbol)
        except (ValueError, TypeError, KeyError) as exc:
            raise HTTPException(422, str(exc)) from exc
    analyze.__annotations__["request"] = AnalysisRequest
    app.post("/v1/analyze", dependencies=[Depends(authenticated)])(analyze)

    def qlstm(request):
        from .qlstm import forecast_next_return
        try:
            return forecast_next_return(request.closes, request.timestamps, request.as_of, epochs=request.epochs)
        except (ValueError, TypeError) as exc:
            raise HTTPException(422, str(exc)) from exc

    qlstm.__annotations__["request"] = QLSTMRequest
    app.post("/v1/forecast/qlstm", dependencies=[Depends(authenticated)])(qlstm)

    class TensorQuboRequest(BaseModel):
        model_config = ConfigDict(extra="forbid")
        matrix: list[list[float]] = Field(min_length=1, max_length=128)
        offset: float = 0.0
        max_width: int = Field(default=15, ge=0, le=20)
        max_bytes: int = Field(default=8388608, ge=1024, le=67108864)

    def tensor_qubo(request):
        from .tensor_portfolio import minimize_qubo
        try:
            return minimize_qubo(**request.model_dump())
        except (ValueError, ArithmeticError, TypeError) as exc:
            raise HTTPException(422, str(exc)) from exc

    tensor_qubo.__annotations__["request"] = TensorQuboRequest
    app.post("/v1/portfolio/tensor-qubo", dependencies=[Depends(authenticated)])(tensor_qubo)

    class MISRequest(BaseModel):
        model_config = ConfigDict(extra="forbid")
        adjacency: list[list[int]] = Field(min_length=1, max_length=12)
        seed: int = Field(default=0, ge=0)
        shots: int = Field(default=512, ge=1, le=8192)
        strategy: str = "inset"

    def informed_mis(request):
        from .informed_mis import quantum_informed_mis
        try:
            return quantum_informed_mis(**request.model_dump())
        except (ValueError, TypeError) as exc:
            raise HTTPException(422, str(exc)) from exc

    informed_mis.__annotations__["request"] = MISRequest
    app.post("/v1/portfolio/quantum-informed-mis", dependencies=[Depends(authenticated)])(informed_mis)

    def price_european(request):
        from .qsp_pricing import european_qsp
        try:
            return european_qsp(**request.model_dump())
        except (ValueError, ArithmeticError) as exc:
            raise HTTPException(422, str(exc)) from exc

    price_european.__annotations__["request"] = EuropeanQSPRequest
    app.post("/v1/valuation/european-qsp", dependencies=[Depends(authenticated)])(price_european)

    def compatible_proposal(request):
        try:
            from .contracts import utc
            from .integration import propose_for_existing_qunbit
            if len(request.prices) != len(request.timestamps) or any(len(row) != len(request.symbols) for row in request.prices):
                raise ValueError("Price matrix shape must match timestamps and symbols")
            prices = pd.DataFrame(request.prices, columns=request.symbols,
                                  index=pd.DatetimeIndex([utc(t) for t in request.timestamps]))
            return propose_for_existing_qunbit(prices, account=request.account, quantum_enabled=request.quantum_enabled,
                                              allocation_control=request.allocation_control)
        except (ValueError, TypeError, KeyError, RuntimeError) as exc:
            raise HTTPException(422, str(exc)) from exc
    compatible_proposal.__annotations__["request"] = CompatibleRequest
    app.post("/v1/qunbit/propose", dependencies=[Depends(authenticated)])(compatible_proposal)
    return app

