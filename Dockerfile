FROM python:3.10-slim

# pdflatex is a real runtime dependency -- generate_cv.py shells out to it
# to compile each CV/cover-letter (see compile_pdf() in generate_cv.py).
# Package set below covers what cv_template.tex.jinja's \usepackage lines
# need (geometry/xcolor/graphicx/enumitem/hyperref/ragged2e/fontenc/amssymb)
# without pulling in texlive-full (~5GB). Deliberately NOT installing
# texlive-fonts-extra (DejaVuSans/tgheros, ~1.7GB on its own -- most of
# the image otherwise): the template already falls back gracefully via
# \IfFileExists{DejaVuSans.sty}{...}{\IfFileExists{tgheros.sty}{...}{}}
# to LaTeX's default font when neither is present, verified by actually
# compiling a real CV in this image and comparing the output.
RUN apt-get update && apt-get install -y --no-install-recommends \
    texlive-latex-base \
    texlive-latex-recommended \
    texlive-latex-extra \
    texlive-fonts-recommended \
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
