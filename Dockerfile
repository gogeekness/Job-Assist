FROM python:3.10-slim

# pdflatex is a real runtime dependency -- generate_cv.py shells out to it
# to compile each CV/cover-letter (see compile_pdf() in generate_cv.py).
# This is why the image is chunky: no lighter substitute exists for actually
# producing the PDF. Package set below covers what cv_template.tex.jinja's
# \usepackage lines need (geometry/xcolor/graphicx/enumitem/hyperref/
# ragged2e/fontenc/amssymb from latex-recommended+extra; DejaVuSans/tgheros
# from fonts-extra) without pulling in texlive-full (~5GB).
RUN apt-get update && apt-get install -y --no-install-recommends \
    texlive-latex-base \
    texlive-latex-recommended \
    texlive-latex-extra \
    texlive-fonts-recommended \
    texlive-fonts-extra \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Not baked in -- mounted/supplied at runtime:
#   .env             -> Langfuse/API keys (docker run --env-file, or a K8s Secret)
#   profiles/<name>/  -> personal CV data (docker run -v, or a K8s PersistentVolume)
#   jobs.db          -> the app creates this on first run if missing (ensure_schema())

ENV HOST=0.0.0.0
ENV PORT=5050
EXPOSE 5050

CMD ["python", "FindJobs.py"]
