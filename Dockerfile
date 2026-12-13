FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY server.py .
# Run as an unprivileged user
RUN useradd --system --no-create-home mcp
USER mcp
ENTRYPOINT ["python", "server.py"]
