FROM python:3.11-slim-bookworm
ARG FILE_UID
ARG FILE_GID
# gVisor mounts a separate tmpfs on an empty /tmp. Keep scratch on the bounded Docker layer.
RUN touch /tmp/.moegal-disk && mkdir -p /workspace && chown "$FILE_UID:$FILE_GID" /workspace
ENV HOME=/tmp
USER ${FILE_UID}:${FILE_GID}
WORKDIR /workspace
CMD ["sleep", "infinity"]
