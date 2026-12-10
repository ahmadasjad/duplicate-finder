# Base Python image
FROM python:3.10-slim

# Set environment variables
ENV PYTHONDONTWRITEBYTECODE 1
ENV PYTHONUNBUFFERED 1
ENV PYTHONPATH=/app

# Set the working directory
WORKDIR /app

# Copy project files
COPY . /app

# Optional FUSE/rclone installation for Google Drive mount mode (enabled in image so UI opt-in works)
ARG INSTALL_GDRIVE_MOUNT=true
RUN export DEBIAN_FRONTEND=noninteractive && \
    if [ "${INSTALL_GDRIVE_MOUNT}" = "true" ]; then \
        apt-get update && \
        apt-get install -y --no-install-recommends fuse3 wget curl ca-certificates unzip && \
        (grep -qxF "user_allow_other" /etc/fuse.conf 2>/dev/null || echo "user_allow_other" >> /etc/fuse.conf) && \
        (bash -o pipefail -c 'wget -qO- https://rclone.org/install.sh | bash' || apt-get install -y --no-install-recommends rclone) && \
        rclone --version && \
        apt-get clean && rm -rf /var/lib/apt/lists/* /var/cache/apt/archives/*; \
    fi && \
    pip install --no-cache-dir -r requirements.txt

# Create mount directory for Google Drive
RUN mkdir -p /mnt/gdrive && chown -R 1000:1000 /mnt/gdrive

# Expose Streamlit's default port
EXPOSE 8501

# Copy container entrypoint (optional script will handle mount lifecycle)
COPY docker/entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

# Use entrypoint so mount/unmount hooks can run; default command runs Streamlit
ENTRYPOINT ["/entrypoint.sh"]
CMD ["streamlit", "run", "app/main.py", "--server.port=8501", "--server.address=0.0.0.0"]
