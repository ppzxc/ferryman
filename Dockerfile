FROM ghcr.io/sigstore/cosign/cosign:v3.1.7@sha256:14c59b6bf8c81a92558aef3628978860e0ca4997797cff8d1bb363d61266134d AS cosign

FROM alpine:3.23@sha256:469c9ea410b9215eaee7976ba6c0639039b444be8e5d638f7abbada189971eb2
RUN apk add --no-cache docker-cli docker-cli-compose python3 tzdata
COPY --from=cosign /ko-app/cosign /usr/local/bin/cosign
COPY ferryman /opt/ferryman/ferryman
RUN printf '#!/bin/sh\nexec python3 -m ferryman "$@"\n' > /usr/local/bin/ferryman && chmod 755 /usr/local/bin/ferryman
ENV PYTHONPATH=/opt/ferryman PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 DOCKER_CONFIG=/etc/ferryman/docker
HEALTHCHECK --interval=60s --timeout=10s --start-period=30s CMD ["ferryman", "alive"]
ENTRYPOINT ["ferryman"]
CMD ["run"]
