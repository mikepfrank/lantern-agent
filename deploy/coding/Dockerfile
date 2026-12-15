ARG BASE=python:3.12-slim-bookworm
FROM ${BASE}
RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends git poppler-utils fonts-dejavu-core python3-pil \
    && rm -rf /var/lib/apt/lists/* \
    && find / -xdev -type f -perm /6000 -exec chmod a-s {} + \
    && mkdir -p /work
COPY render_pdf.py /opt/lantern/render_pdf.py
COPY verify_extracts.py /opt/lantern/verify_extracts.py
COPY render_image.py /opt/lantern/render_image.py
RUN /usr/bin/python3 -I -c "from PIL import features; assert all(features.check(f) for f in ('jpg', 'webp', 'zlib'))"
COPY receive_import.py /opt/lantern/receive_import.py
COPY receive_clone.py /opt/lantern/receive_clone.py
USER 65532:65532
WORKDIR /work
ENTRYPOINT ["/bin/sh"]
