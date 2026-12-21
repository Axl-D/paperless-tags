FROM python:3.12-alpine
WORKDIR /app
COPY app/ /app/
ENV PYTHONUNBUFFERED=1
EXPOSE 8092
CMD ["python3", "server.py"]
