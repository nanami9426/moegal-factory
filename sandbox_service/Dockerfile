FROM python:3.11-bookworm
ARG FILE_UID
ARG FILE_GID
# gVisor mounts a separate tmpfs on an empty /tmp. Keep scratch on the bounded Docker layer.
RUN curl --version && test -s /etc/ssl/certs/ca-certificates.crt \
    && touch /tmp/.moegal-disk && mkdir -p /workspace && chown "$FILE_UID:$FILE_GID" /workspace
ENV HOME=/tmp
COPY turn_files.py /opt/moegal/turn_files.py
COPY disk.py disk_operations.py /opt/moegal/filesystem_service/
LABEL moegal.turn-files="1"
USER ${FILE_UID}:${FILE_GID}
WORKDIR /workspace
CMD ["sleep", "infinity"]
