FROM python:3.13-slim@sha256:8ecf205d1da0963036b80808e1d91b2a92c6eb305ecf9e663b5b4934e33d0f1f
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY *.py .
# The log volume takes its owner from this folder.
RUN mkdir /data && chown 10001 /data
RUN useradd --uid 10001 --no-create-home gateway
USER gateway
# One worker: the log in milestone 4 allows a single writer.
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
