FROM python:3.12-slim
WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY careers_mcp ./careers_mcp
RUN pip install --no-cache-dir .
ENTRYPOINT ["careers-mcp"]
