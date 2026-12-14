# dbr: the data-broker removal agent, run as an Azure Container Apps job.
# The image holds code only. Household data is mounted at /data at run time.
FROM python:3.12-slim AS build
WORKDIR /src
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install --no-cache-dir --prefix=/install ".[azure]"

FROM python:3.12-slim
RUN useradd --create-home --uid 10001 dbr
COPY --from=build /install /usr/local
USER dbr
ENV PYTHONUNBUFFERED=1 \
    DBR_SENDING_ENABLED=false
ENTRYPOINT ["dbr"]
CMD ["check"]
