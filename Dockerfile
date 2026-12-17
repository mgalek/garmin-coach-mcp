FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY garmin.py server.py sleep_android.py ./

RUN useradd --create-home app && chown -R app /app
USER app

CMD ["python", "server.py"]
