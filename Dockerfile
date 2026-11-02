FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app

WORKDIR /app

COPY mynsn/requirements.txt /app/mynsn/requirements.txt

RUN pip install --no-cache-dir \
      -r /app/mynsn/requirements.txt \
      z3-solver==4.13.0 \
      "pydantic-settings>=2.0" \
      "openai>=1.0" \
      "anthropic>=0.20"

COPY . /app

RUN mkdir -p /data

EXPOSE 8100 8200

CMD ["uvicorn", "mynsn.backend.main:app", "--host", "0.0.0.0", "--port", "8200"]
