FROM python:3.14.8-slim@sha256:fbecd461fc72d21b2143c6eaba25143738079154a6d0ea3da3aec724f50eed4a

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONUTF8=1 QUNBIT_MODE=paper
WORKDIR /opt/qunbit
COPY requirements.lock /tmp/qunbit-requirements.lock
RUN python -m pip install --no-cache-dir --disable-pip-version-check --only-binary=:all: --require-hashes -r /tmp/qunbit-requirements.lock
COPY app/ /opt/qunbit/
USER 10001:10001
STOPSIGNAL SIGINT
CMD ["python", "-m", "backend.server", "--data", "/data", "--port", "8765"]
