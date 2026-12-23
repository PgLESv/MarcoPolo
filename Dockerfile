FROM python:3.14-slim
WORKDIR /app
COPY pinger.py .
COPY web web
CMD ["python", "-u", "pinger.py", "/data"]
