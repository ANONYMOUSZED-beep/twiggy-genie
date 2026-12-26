FROM python:3.12-slim
WORKDIR /srv
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 TWIGGY_DB_PATH=/data/twiggy.sqlite3 TWIGGY_CATALOGUE_DB_PATH=/srv/catalogue.sqlite3
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app app
ADD https://d2ufls9ug2ki79.cloudfront.net/uploaded/1797832421911-twiggy_genie_v1.zip /tmp/dataset.zip
RUN echo "c05d33d4d9099778d618b759b38c6c995690047e83b50cb12ba56ad35ce5c68f  /tmp/dataset.zip" | sha256sum -c - \
 && python -m app.seed_catalogue /tmp/dataset.zip \
 && chmod 444 /srv/catalogue.sqlite3 \
 && useradd --uid 10001 --no-create-home twiggy \
 && install -d -o twiggy -g twiggy /data
USER twiggy
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s CMD python -c "import os,urllib.request;urllib.request.urlopen('http://127.0.0.1:'+os.getenv('PORT','8000')+'/health',timeout=3)"
CMD ["sh","-c","exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}"]
