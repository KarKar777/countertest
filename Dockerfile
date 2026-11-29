# Среда жюри: системный Python 3.12.3 и GNU g++.
FROM ubuntu:24.04
RUN apt-get update \
 && apt-get install -y --no-install-recommends python3 bubblewrap libseccomp2 g++ ca-certificates \
 && /usr/bin/python3 -c 'import sys; assert sys.version_info[:3] == (3, 12, 3), sys.version' \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /repo
ENV PYTHONDONTWRITEBYTECODE=1
ENTRYPOINT ["python3", "-m", "harness"]
