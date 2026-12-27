FROM python:3.12-alpine

WORKDIR /usr/src/app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
ADD https://unpkg.com/@zxing/library@0.21.3/umd/index.min.js ./app/zxing.min.js

ENV PYTHONUNBUFFERED=1
EXPOSE 8099

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8099", "--proxy-headers", "--forwarded-allow-ips", "*"]
