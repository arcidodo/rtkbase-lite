# --- build RTKLIB str2str (rtklibexplorer demo5) ---------------------------
FROM debian:bookworm-slim AS build
ARG RTKLIB_REF=75a2e56275485b21a67bd35bc94bbeb8936e1a74
RUN apt-get update && apt-get install -y --no-install-recommends git build-essential ca-certificates \
 && rm -rf /var/lib/apt/lists/*
RUN git clone https://github.com/rtklibexplorer/RTKLIB.git /src \
 && git -C /src checkout ${RTKLIB_REF} \
 && make -C /src/app/consapp/str2str/gcc -j"$(nproc)"

# --- runtime ----------------------------------------------------------------
FROM python:3.12-slim
LABEL org.opencontainers.image.source="https://github.com/arcidodo/rtkbase-lite" \
      org.opencontainers.image.description="RTK base station: str2str + web UI" \
      org.opencontainers.image.licenses="MIT"
COPY --from=build /src/app/consapp/str2str/gcc/str2str /usr/local/bin/str2str
RUN pip install --no-cache-dir flask==3.1.* waitress==3.0.*
WORKDIR /app
COPY app/ /app/
ENV DATA_DIR=/data WEB_PORT=80 PYTHONUNBUFFERED=1
VOLUME /data
EXPOSE 80 2101
CMD ["python", "app.py"]
