FROM python:3.11-slim

# ffmpeg does the encode; libraqm lets Pillow shape complex Indic scripts.
RUN apt-get update && apt-get install -y --no-install-recommends \
      ffmpeg \
      libraqm0 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Fail the build if Pillow cannot shape with RAQM: without it every Indic video
# silently misrenders (basic layout instead of complex shaping).
RUN python -c "from PIL import features; assert features.check('raqm'), 'Pillow has no RAQM support'"

COPY assets/ ./assets/
COPY build_video.py callback.py app.py ./

# build_video.py reads the bundled fonts from here (see FONT_DIR).
ENV VIDEO_FONT_DIR=/app/assets/fonts

# Functions Framework serves the `render` handler; Cloud Run injects $PORT.
# --source is required because our handler is in app.py, not the default main.py.
CMD ["functions-framework", "--target=render", "--source=app.py"]
