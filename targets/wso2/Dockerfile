# Baseline target: wso2/fhir-mcp-server built from PyPI, pinned.
# python:3.12-slim is multi-arch, so this runs natively on Apple Silicon.
FROM python:3.12-slim
RUN pip install --no-cache-dir fhir-mcp-server==0.11.0
ENV FHIR_MCP_HOST=0.0.0.0 \
    FHIR_MCP_PORT=8000
EXPOSE 8000
CMD ["fhir-mcp-server", "--transport", "streamable-http"]
