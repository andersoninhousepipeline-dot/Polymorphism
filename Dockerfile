# Fertility Genetics Report — container image (code only).
# Data files (panel Excels, fertility_inhouse.db, header/footer images) contain
# PHI or are large and are NOT baked in — mount them at runtime, e.g.:
#
#   docker build -t fertility-report .
#   docker run -p 8080:8080 \
#     -v /srv/fertility/panels:/app/panels:ro \
#     -v /srv/fertility/fertility_inhouse.db:/app/fertility_inhouse.db:ro \
#     -v /srv/fertility/header.jpg:/app/header.jpg:ro \
#     -v /srv/fertility/footer.png:/app/footer.png:ro \
#     -v /srv/fertility/data:/app/webapp/data \
#     -e FERTILITY_FEMALE_PANEL=/app/panels/female.xlsx \
#     -e FERTILITY_MALE_PANEL=/app/panels/male.xlsx \
#     fertility-report
FROM python:3.12-slim

WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONPATH=/app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Code only (data excluded via .dockerignore / mounted at runtime)
COPY fertility_pipeline_v2.py fertility_pdf.py build_fertility_db.py ./
COPY webapp ./webapp

EXPOSE 8080
CMD ["uvicorn", "webapp.main:app", "--host", "0.0.0.0", "--port", "8080"]
