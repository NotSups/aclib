FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    ACLIB_HOST=0.0.0.0 \
    PORT=8000 \
    ACLIB_DB=/data/deals.db

WORKDIR /opt/aclib
COPY app.py sniper.py ./
COPY static ./static
RUN mkdir -p /data
VOLUME ["/data"]
EXPOSE 8000
CMD ["python", "app.py"]
