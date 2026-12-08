FROM python:3.12-slim
LABEL kr.zoj.problems.runtime-contract="bluegreen-v1"

ENV PYTHONUNBUFFERED=1 PROBLEMS_DATA_DIR=/data
WORKDIR /srv
COPY requirements.txt /tmp/problems-requirements.txt
COPY vendor/zoj_lsp_auth-1.1.0-py3-none-any.whl vendor/zoj_lsp_auth.sha256 /srv/vendor/
RUN cd /srv/vendor && sha256sum -c zoj_lsp_auth.sha256
RUN pip install --no-cache-dir -r /tmp/problems-requirements.txt \
    && useradd --system --uid 10001 problems \
    && mkdir /data && chown problems /data
COPY problems_service/ /srv/problems_service/
USER problems
EXPOSE 8073
CMD ["uvicorn", "problems_service.main:app", "--host", "0.0.0.0", "--port", "8073"]
