FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 HF_HOME=/models
RUN pip install --index-url https://download.pytorch.org/whl/cpu torch && \
    pip install sentence-transformers==3.3.1 fastapi==0.115.6 uvicorn==0.34.0 python-multipart==0.0.20 pillow
WORKDIR /srv
COPY server.py .
# models are downloaded on first start into the "models" volume
CMD ["uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8001"]
