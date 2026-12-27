FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PYTHONPATH=/app/src

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends git nodejs \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt pyproject.toml ./
RUN pip install --no-cache-dir -r requirements.txt pytest httpx pillow

COPY . .

# No persistent test cache/log files inside the image or container.
ENV PYTEST_ADDOPTS="-p no:cacheprovider -q"

CMD ["python", "-m", "pytest", "-q"]
