FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY server.py github_client.py ./
COPY pipeline ./pipeline
# Run as an unprivileged user that can write only to the warehouse directory
RUN useradd --system --no-create-home mcp && mkdir data && chown mcp data
USER mcp
VOLUME /app/data
ENTRYPOINT ["python", "server.py"]
