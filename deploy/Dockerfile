FROM python:3.13-slim
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app
COPY static ./static
COPY sifter-exporter ./sifter-exporter
RUN useradd -u 1000 -M overlord
USER overlord
ENV OVERLORD_DB=/srv/data/overlord.db
EXPOSE 8470
CMD ["uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", "8470", "--workers", "1", "--proxy-headers"]
