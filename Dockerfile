FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    WEB_VIZ_MAX_UPLOAD_MB=128

WORKDIR /app
RUN groupadd --gid 10001 annotation \
    && useradd --uid 10001 --gid annotation --no-create-home annotation \
    && mkdir saved_datasets eval_data \
    && chown annotation:annotation saved_datasets eval_data

COPY annotation/*.py annotation/
COPY index.html prepared_sessions.js ./
COPY conversation_annotation/*.html conversation_annotation/*.js conversation_annotation/*.css conversation_annotation/
COPY dependency_parsing/*.html dependency_parsing/*.js dependency_parsing/*.css dependency_parsing/
COPY sample_data/ sample_data/

USER 10001:10001
EXPOSE 8000
CMD ["python", "-m", "annotation.server", "--host", "0.0.0.0", "--port", "8000"]
