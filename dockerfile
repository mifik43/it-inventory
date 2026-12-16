FROM python:3.13-slim

WORKDIR /app

COPY requirements.txt . 
RUN pip install --no-cache-dir -r requirements.txt

COPY ./static/ ./static/
COPY ./templates/ ./templates/
COPY ./migrations/ ./migrations/

COPY ./*.py .

expose 8000

CMD ["gunicorn", "--bind", "0.0.0.0:8000", "--workers", "1", "--threads", "32", "app:app"]