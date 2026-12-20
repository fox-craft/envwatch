FROM python:3.12-slim
# rasterio wheels bundle GDAL but still need expat
RUN apt-get update && apt-get install -y --no-install-recommends libexpat1 ca-certificates && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY pyproject.toml ./
COPY envwatch ./envwatch
RUN pip install --no-cache-dir ".[postgres]"
COPY config ./config
# optional settings of one server, mounted here and named by ENVWATCH_CONFIG
RUN mkdir custom
ENTRYPOINT ["envwatch"]
CMD ["run"]
