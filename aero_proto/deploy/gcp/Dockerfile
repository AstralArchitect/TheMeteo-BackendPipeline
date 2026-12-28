# Stage 1: compile native C GRIB2/CCSDS decoder (libaero_grib.so)
FROM python:3.12-slim AS builder

RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    libc6-dev \
    make \
    libaec-dev \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /build/c_decoder
COPY c_decoder/aero_grib.c c_decoder/Makefile ./
RUN make clean && make

# Stage 2: minimal runtime for Cloud Run Job (4x/day AROME 48h batch)
FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
    libaec0 \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY deploy/gcp/requirements.batch.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

COPY aero_proto/ ./aero_proto/
COPY c_decoder/aero_grib.c c_decoder/Makefile ./c_decoder/
COPY --from=builder /build/c_decoder/libaero_grib.so ./c_decoder/libaero_grib.so
COPY deploy/gcp/run_batch_job.py ./run_batch_job.py

ENV PYTHONUNBUFFERED=1 \
    AERO_OUT_DIR=/tmp/aero_out \
    AERO_HOURS=48 \
    AERO_WORKERS=7

ENTRYPOINT ["python3", "run_batch_job.py"]
