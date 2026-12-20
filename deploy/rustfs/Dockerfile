# One-shot setup of the bucket and the read-only key. Build context: repository root.
ARG RUSTFS_CLI_VERSION=v0.1.38
FROM rustfs/rc:${RUSTFS_CLI_VERSION}
COPY deploy/rustfs/init.sh /init.sh
ENTRYPOINT ["/bin/sh", "/init.sh"]
