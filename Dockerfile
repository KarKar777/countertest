# Linux runtime for the harness: bubblewrap + seccomp + GNU g++ and system Python 3.11 under /usr,
# the configuration the original sandbox (harness/runner.py, LinuxSandbox) expects.
FROM debian:bookworm-slim
RUN apt-get update \
 && apt-get install -y --no-install-recommends python3 bubblewrap libseccomp2 g++ ca-certificates \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /repo
ENV PYTHONDONTWRITEBYTECODE=1
ENTRYPOINT ["python3", "-m", "harness"]
