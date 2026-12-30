FROM python:3.13-slim@sha256:8ecf205d1da0963036b80808e1d91b2a92c6eb305ecf9e663b5b4934e33d0f1f
WORKDIR /app
COPY *.py .
# The independent verifier, from its own folder. Nothing here comes from the gateway.
COPY --from=verifier verify_log.py .
RUN useradd --uid 10005 --no-create-home reconciler
USER reconciler
ENTRYPOINT ["python", "reconcile.py"]
