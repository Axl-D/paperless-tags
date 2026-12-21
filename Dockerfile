FROM python:3.12-alpine@sha256:3ed2b2d6f92e4b4fce1ae0ea0e6759f05799626387ec288962e947565ab7d3dc
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
RUN addgroup -S -g 10001 app && adduser -S -D -H -u 10001 -G app app
COPY --chown=app:app app/ /app/
USER app
EXPOSE 8092
CMD ["python3", "server.py"]
