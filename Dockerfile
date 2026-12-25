FROM python:3.13-slim
WORKDIR /srv
COPY pyproject.toml README.md ./
COPY app ./app
COPY demo ./demo
RUN pip install --no-cache-dir . && pip uninstall -y wildflower-wholesale \
 && useradd --system --uid 10001 portal && mkdir /data && chown portal /data
USER portal
ENV WF_DATA_DIR=/data PYTHONUNBUFFERED=1
VOLUME /data
EXPOSE 8000
HEALTHCHECK CMD python -c "import urllib.request as u; u.urlopen('http://127.0.0.1:8000/health', timeout=3)"
# One process on purpose: the timer that runs autopilot lives inside it.
CMD ["uvicorn", "--factory", "app.main:create", "--host", "0.0.0.0", "--port", "8000"]
