FROM alpine:3.24

# the postgres client must be at least as new as the backed up postgres servers
RUN apk add --no-cache \
      gnupg \
      postgresql18-client \
      py3-yaml \
      python3 \
      rclone \
      supercronic \
      tzdata

ENV TZ=Europe/Berlin

COPY src/backup.py /app/backup.py

ENTRYPOINT ["python3", "/app/backup.py"]
