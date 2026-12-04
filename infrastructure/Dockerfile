# Perfil de laboratorio CPU. Construir desde la raíz con -f infrastructure/Dockerfile.
FROM python:3.14.8-slim
WORKDIR /app
COPY backtesting backtesting
COPY engines/quantum engines/quantum
COPY learning learning
COPY research_data research_data
USER 65534:65534
CMD ["python","-m","learning.lab","--db","/tmp/lab.sqlite3"]
