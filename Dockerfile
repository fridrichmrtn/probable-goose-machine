FROM python:3.11-slim

WORKDIR /app

COPY requirements.txt ./
RUN python -m pip install --no-cache-dir -r requirements.txt

# Prompts live under src/gander/prompts/, so copying src/ pulls them in too.
COPY src/ src/
COPY app.py ./

ENV PYTHONPATH=/app/src
# Unbuffered stdout/stderr so structlog operability events flush immediately;
# otherwise a container kill can swallow the last buffered events — exactly the
# ones that would explain why it died.
ENV PYTHONUNBUFFERED=1
# Gradio's default port; the Railway service sets PORT=7860 to match. Bind to all
# interfaces so the container is reachable from the host.
ENV GRADIO_SERVER_NAME=0.0.0.0
EXPOSE 7860

# Liveness: GET Gradio's /config (served once the app is up). slim has no
# curl/wget, so use stdlib urllib. start-period covers import + check_env boot
# before failures count against the container.
HEALTHCHECK --interval=30s --timeout=5s --start-period=40s --retries=3 CMD python -c "import urllib.request, sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:7860/config', timeout=4).status == 200 else 1)"

# OPENROUTER_API_KEY must be injected at runtime (-e or compose secrets); the
# app calls gander.llm.check_env() at startup and exits if it is unset.
#
# The loop keeps the page's promise that uploads are gone within an hour. It also
# covers what Gradio's delete_cache misses: aborted uploads and report files.
CMD ["sh", "-c", "while sleep 300; do find /tmp -type f -cmin +50 -delete; done & exec python app.py"]
