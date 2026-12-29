FROM python:3.13-slim-bookworm@sha256:a5a7017efc5969e00ae2b91c8eb0631049a569652aa4ffc4501769049ae45c72
WORKDIR /example
COPY examples/requirements.txt examples/constraints.txt /example/
RUN pip install --no-cache-dir -r requirements.txt && pip check
COPY examples/backend /example/backend
COPY examples/idp /example/idp
COPY public/vendor/notelligent-ui/notelligent-ui.css /public/vendor/notelligent-ui/notelligent-ui.css
COPY scripts /example/scripts
RUN useradd --uid 10001 --create-home fixture && mkdir -p /data && chown fixture /data
USER fixture
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
CMD ["uvicorn", "backend.app:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
