ARG BASE=python:3.12-slim-bookworm
FROM ${BASE} AS science
RUN mkdir /opt/science && chown 65532:65532 /opt/science
COPY --chmod=0444 science.lock /tmp/science.lock
USER 65532:65532
RUN python3 -I -m pip --isolated --disable-pip-version-check --no-cache-dir download \
    --index-url https://pypi.org/simple --only-binary=:all: --no-deps --require-hashes \
    --dest /tmp/wheels -r /tmp/science.lock
# Keep pip from the base image. Never build source archives or contact an
# index when installing. Only the completed environment enters the image.
RUN --network=none python3 -I -m venv --without-pip --system-site-packages /opt/science \
    && /opt/science/bin/python3 -I -m pip --isolated --disable-pip-version-check --no-cache-dir install \
        --no-index --find-links=/tmp/wheels --only-binary=:all: --no-deps --require-hashes \
        --no-compile -r /tmp/science.lock \
    && /opt/science/bin/python3 -I -m pip --isolated --disable-pip-version-check check \
    && rm /opt/science/lib/python3.12/site-packages/PIL/_imagingmath.*.so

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
COPY --from=science --chown=0:0 /opt/science /opt/science
# GHSA-rr9w-vmjp-9cg9. Omit the affected optional native module from both
# interpreters until their respective fixed builds have been reviewed.
RUN rm /usr/lib/python3/dist-packages/PIL/_imagingmath.*.so
ENV PATH="/opt/science/bin:${PATH}" MPLBACKEND=Agg MPLCONFIGDIR=/tmp/matplotlib OPENBLAS_NUM_THREADS=1
USER 65532:65532
WORKDIR /work
RUN --network=none python3 -I -c "import importlib.util as u, numpy, matplotlib, PIL; assert not u.find_spec('PIL._imagingmath')" \
    && /usr/bin/python3 -I -c "import importlib.util as u, PIL; assert not u.find_spec('PIL._imagingmath')"
ENTRYPOINT ["/bin/sh"]
