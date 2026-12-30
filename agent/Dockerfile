FROM python:3.13-slim@sha256:8ecf205d1da0963036b80808e1d91b2a92c6eb305ecf9e663b5b4934e33d0f1f
RUN useradd --uid 10002 --no-create-home agent
USER agent
# Idles until a test or a person runs something in it. The agent itself is
# added in milestone 5.
CMD ["sleep", "infinity"]
