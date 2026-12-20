# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
FROM python:3.12-slim
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 DESIGNER_DB=/data/brain.db IDEMIND_STUDIO=1 IDEMIND_EDITION=community IDEMIND_DISPLAY_PREVIEW_WRITES=1
COPY requirements.lock ./
RUN python -m pip install --no-cache-dir --only-binary=:all: --require-hashes -r requirements.lock && groupadd --gid 10001 idemind && useradd --uid 10001 -g idemind -M idemind && install -d -m 0700 -o idemind -g idemind /data
COPY designer_brain/ ./designer_brain/
COPY designer_memory/ ./designer_memory/
COPY LICENSE NOTICE.md community.py ./
USER 10001:10001
ENTRYPOINT ["python","community.py"]
CMD ["serve","--local-user","personal"]
