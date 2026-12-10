FROM python:3.13-slim

RUN pip install --no-cache-dir boto3 cryptography

WORKDIR /app
COPY cf_proxy.py /app/cf_proxy.py

EXPOSE 8080
CMD ["python", "/app/cf_proxy.py"]
